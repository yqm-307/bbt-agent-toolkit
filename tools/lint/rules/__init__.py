"""Built-in C++ design checks and their Chinese finding messages."""
from . import buffer_length, handle_borrow, stack_objects, string_view_borrow, vector_borrow
from .stack_objects import inspect


CHECKS = [
    *vector_borrow.CHECKS,
    *string_view_borrow.CHECKS,
    *handle_borrow.CHECKS,
    *buffer_length.CHECKS,
    *stack_objects.CHECKS,
]

# Source: bbtools-pub tools/lint/core/design_zh.py (built-in rules only).
# Index by rule, not English prose: two checks can observe the same facts but ask different questions.
_MESSAGES = {
    'vector-iterator-borrow': '第 {facts[change][line]} 行的 {facts[operation]} 可能使迭代器 {symbol} 失效。先复制所需值，或在修改后确认目标仍在并重新定位。',
    'unique-reset-borrow': '第 {facts[change][line]} 行的 reset 可能销毁 {symbol} 指向的对象。请在 reset 前用完旧借用，或先复制所需值。',
    'buffer-length-origin': 'write 的数据来自 {facts[buffer_name]}.data()，长度却来自 {facts[length_name]}.size()，可能读过界或截断。请从同一字符串取数据和长度。',
    'large-auto-object': '{symbol}（{facts[type]}）占 {facts[size_bytes]} 字节：优先级 {facts[priority]}，证据 {facts[size_evidence]}，栈归属 {facts[stack_domain]}。',
    'dynamic-stack-allocation': '{symbol}：动态栈分配（{facts[allocation]}），栈归属 {facts[stack_domain]}。',
    'vector-emplace-borrow': '第 {facts[borrow][line]} 行的 {symbol} 引用第 {facts[owner][line]} 行的 vector 元素。'
                             '第 {facts[change][line]} 行 emplace_back 可能引发扩容；请先复制值，或记下原下标并在追加后重新取引用。',
    'vector-emplace-result-borrow': '第 {facts[borrow][line]} 行的 {symbol} 是第 {facts[owner][line]} 行的 vector 经 emplace_back 返回的引用。'
                                    '第 {facts[change][line]} 行 {facts[operation]} 可能使它失效；请先复制值，或记录原下标后重新取引用。',
    'vector-push-borrow': '第 {facts[borrow][line]} 行的 {symbol} 引用第 {facts[owner][line]} 行的 vector 元素。'
                          '第 {facts[change][line]} 行 push_back 可能引发扩容；请先复制值，或按原下标重新取引用，追加后的 back() 指向新元素。',
    'vector-pop-borrow': '第 {facts[borrow][line]} 行的 {symbol} 引用第 {facts[owner][line]} 行容器的末元素。'
                         '第 {facts[change][line]} 行 pop_back 后引用可能失效；如需原值，请在移除前复制。',
    'vector-storage-borrow': '第 {facts[borrow][line]} 行的 {symbol} 借用第 {facts[owner][line]} 行的 vector 元素。'
                             '第 {facts[change][line]} 行 {facts[operation]} 可能使引用失效；请先复制值，或确认元素仍存在后重新取引用。',
    'string-storage-borrow': '第 {facts[borrow][line]} 行的 {symbol} 借用第 {facts[owner][line]} 行的字符串。'
                             '第 {facts[change][line]} 行 {facts[operation]} 可能使视图失效；请先复制字符串或在修改后重新取视图。',
    'string-view-invalidation': '第 {facts[borrow][line]} 行的 {symbol} 借用第 {facts[owner][line]} 行的字符串。'
                                '第 {facts[change][line]} 行 += 追加可能使旧视图失效；请先复制字符串或在修改后重新取视图。',
    'vector-borrow-invalidation': '第 {facts[borrow][line]} 行的 {symbol} 借用第 {facts[owner][line]} 行的 vector 元素。'
                                  '第 {facts[change][line]} 行 push_back 可能引发扩容；请先复制值或在修改后重新取引用。',
}


def message_zh(row):
    """Translate a built-in finding without changing its facts or identifiers."""
    template = _MESSAGES.get(row['key'].removeprefix('design.'))
    return template.format_map(row) if template else row['message']
