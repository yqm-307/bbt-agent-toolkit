# C++ 示例：让提交、关闭和通知各有清楚的边界

一个服务端入口收下消息并通知调用方。这里的 `Close` 只关闭接收，不排空；已提交的消息留在组件内。提交成功与通知成功是两件事。示例使用 C++17，非生产组件；许可见 [C++ 示例许可](cpp-examples-LICENSE.txt)。

<a id="split-state"></a>
## 反例：让调用者拼装一次提交

`Submit` 可见地返回拒绝，却已经把消息推进队列；改成先读 `closed` 也无法解决多调用者同时修改。队列又只借用调用方的文本，修改接收缓冲就改掉了已接收消息。断言复现这两个错误，不执行悬空访问，也不用故意死锁来证明有风险。

```cpp
#include <cassert>
#include <string>
#include <string_view>
#include <vector>

struct Inbox {
    bool closed = false;
    std::vector<std::string_view> pending;
};

bool Submit(Inbox& inbox, std::string_view text)
{
    inbox.pending.push_back(text);
    return !inbox.closed;
}

int main()
{
    std::string incoming = "first";
    Inbox open;
    assert(Submit(open, incoming));
    incoming[0] = 'F';
    assert(open.pending.front() == "First");  // 借用的接收缓冲改变了队列内容。

    Inbox closed;
    closed.closed = true;
    const auto before = closed.pending.size();
    assert(!Submit(closed, incoming));
    assert(closed.pending.size() == before + 1);  // 拒绝却改变了状态。
}
```

<a id="owned-state"></a>
## 好例：一处提交，解锁后通知，延迟消费持有值

- **状态归组件**：关闭标记、队列及保护它们的锁不外借，检查和入队在同一临界区。在锁内成功入队就是提交点；被拒时不改队列，也不通知。
- **同步通知能重入**：通知在锁外执行，可以读快照或关闭组件。通知拿到本次消息的借用视图（只在通知内有效），而不借用可能重新分配的队列内部存储；重入读到的是当时状态，不是历史快照。本例若回调抛出则向调用方传播，已提交消息不回滚；调用方不能把通知异常当作拒绝重试。
- **延迟工作要自持**：调用者在通知期间复制文本进任务闭包；任务不捕获 `Inbox`、输入视图或回调的局部引用。这里把一次延迟执行写在调用点就够，不引入调度框架。若消费确实在通知返回前完成，才直接借用。

```cpp
#include <cassert>
#include <functional>
#include <mutex>
#include <string>
#include <string_view>
#include <vector>

class Inbox {
public:
    enum class SubmitResult { Accepted, Closed };

    SubmitResult Submit(std::string_view text, const std::function<void(std::string_view)>& on_accepted)
    {
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            if (closed_) {
                return SubmitResult::Closed;
            }
            pending_.emplace_back(text);
        }
        // 通知可能再次进入 Inbox；临界区到这里已经结束。
        on_accepted(text);
        return SubmitResult::Accepted;
    }

    void Close()
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        closed_ = true;
    }

    std::vector<std::string> Snapshot() const
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        return pending_;
    }

private:
    mutable std::mutex mutex_;
    bool closed_ = false;
    std::vector<std::string> pending_;
};

void CheckReentrantClose()
{
    Inbox inbox;
    int notifications = 0;
    const auto on_accepted = [&](std::string_view received) {
        ++notifications;
        assert(received == "first");
        assert(inbox.Snapshot() == std::vector<std::string>{"first"});
        inbox.Close();
    };
    const auto accepted = inbox.Submit("first", on_accepted);
    assert(accepted == Inbox::SubmitResult::Accepted);
    assert(notifications == 1);

    const auto before = inbox.Snapshot();
    const auto rejected = inbox.Submit("second", on_accepted);
    assert(rejected == Inbox::SubmitResult::Closed);
    assert(inbox.Snapshot() == before);
    assert(notifications == 1);
}

void CheckDeferredCopy()
{
    std::function<std::string()> consume_later;
    {
        Inbox inbox;
        std::string incoming = "first";
        const auto accepted = inbox.Submit(incoming, [&](std::string_view received) {
            consume_later = [text = std::string(received)] { return text; };
        });
        assert(accepted == Inbox::SubmitResult::Accepted);
        assert(consume_later);
        incoming[0] = 'F';
        assert(inbox.Snapshot() == std::vector<std::string>{"first"});
        assert(consume_later() == "first");  // 输入仍活着，但内容已变。
    }
    assert(consume_later() == "first");  // 输入与组件均已销毁。
}

int main()
{
    CheckReentrantClose();
    CheckDeferredCopy();
}
```

在工具箱根运行 `python3 -I standards/cpp/examples/check_examples.py`。需要 Python 3.7+、PATH 中的 g++（支持 C++17、`-pthread`）及可写、可执行的临时目录（尊重 `TMPDIR`）；不自动安装。重入由同步调用实测，任务仅验证延迟执行的寿命边界，不声称已验证并发调度、对象并发销毁或性能。
