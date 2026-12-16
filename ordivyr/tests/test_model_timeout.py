from ordivyr import agentloop as AL, providers as PV


def _seen_timeout(tmp_path, base, **kw):
    seen = []
    def http(method, url, headers, body, timeout):
        seen.append(timeout)
        return 200, b'{"choices":[{"message":{"content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}'
    AL.run("openai", base, "k", "m", "s", "p", AL.ToolBox(tmp_path), http=http, **kw)
    return seen[0]


def test_local_models_get_longer_than_hosted(tmp_path):
    assert PV.request_timeout("http://127.0.0.1:8080/v1") == 300 and PV.request_timeout("https://api.openai.com/v1") == 90
    assert _seen_timeout(tmp_path, "http://localhost:1/v1") == 300
    assert _seen_timeout(tmp_path, "https://api.openai.com/v1") == 90


def test_explicit_timeout_wins(tmp_path):
    assert _seen_timeout(tmp_path, "http://127.0.0.1:1/v1", timeout=7) == 7


def test_fallback_uses_each_endpoints_timeout():
    seen = []
    def http(method, url, headers, body, timeout):
        seen.append(timeout)
        if len(seen) == 1:
            return 400, b'{}'
        return 200, b'{"choices":[{"message":{"content":"ok"}}]}'
    chain = [dict(protocol="openai", model="m", base=b)
             for b in ("http://localhost:8000/v1", "https://api.openai.com/v1")]
    assert PV.chat_with_fallback(chain, "", [], http=http)[0] == "ok"
    assert seen == [300, 90]
    PV.chat("openai", chain[0]["base"], "", "m", "", [], http=http, timeout=7)
    assert seen[-1] == 7
