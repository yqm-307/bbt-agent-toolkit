"""post_api_request：model 与耗时必记（秒转毫秒），token 字段存在才记。"""

from harness import PluginCase


class LlmCallTest(PluginCase):

    def test_records_model_and_duration_in_ms(self):
        self.start_run(session="s1")
        self.hook("post_api_request", session_id="s1", model="glm-5.3-flash", api_duration=1.25)
        self.assertEqual(self.events()[-1]["kind"], "llm.call")
        self.assertEqual(self.event_data(), {"model": "glm-5.3-flash", "duration_ms": 1250.0})

    def test_records_tokens_when_usage_present(self):
        self.start_run(session="s1")
        self.hook("post_api_request", session_id="s1", model="glm", api_duration=2.0,
                  usage={"input_tokens": 11, "output_tokens": 7, "total_tokens": 18})
        self.assertEqual(self.event_data(),
                         {"model": "glm", "duration_ms": 2000.0,
                          "input_tokens": 11, "output_tokens": 7})

    def test_omits_null_token_fields(self):
        self.start_run(session="s1")
        self.hook("post_api_request", session_id="s1", model="glm", api_duration=1.0,
                  usage={"input_tokens": None, "output_tokens": 5})
        self.assertEqual(self.event_data(),
                         {"model": "glm", "duration_ms": 1000.0, "output_tokens": 5})

    def test_unbound_session_records_nothing_and_creates_no_database(self):
        self.hook("post_api_request", session_id="ghost", model="glm", api_duration=1.0,
                  usage={"input_tokens": 1, "output_tokens": 1})
        self.assertFalse(self.db.exists())
