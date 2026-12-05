import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request

import yaml

import routerctl
from test_litellm_patches import mcp_history

# Forma del 400 de z.ai cuando el prompt excede su ventana (endpoint Anthropic).
ZAI_WINDOW_ERROR = {"type": "error", "error": {"type": "invalid_request_error", "code": "1261",
                                               "message": "[1261][Prompt exceeds max length]"}}


def reply(handler, status, body):
    encoded = json.dumps(body).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(encoded)))
    handler.end_headers()
    handler.wfile.write(encoded)


def serve(testcase, handler):
    """Levanta el proveedor simulado y devuelve su URL base."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    testcase.addClassCleanup(server.server_close)
    testcase.addClassCleanup(server.shutdown)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


def stop_proxy(testcase):
    if testcase.process.poll() is None:
        os.killpg(testcase.process.pid, signal.SIGTERM)
        try:
            testcase.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(testcase.process.pid, signal.SIGKILL)
            testcase.process.wait(timeout=5)


def stage_proxy(testcase, data):
    """Publica la configuracion y levanta un proxy de prueba en un puerto efímero."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        data["router"]["port"] = listener.getsockname()[1]
    module = routerctl.generator()
    module.validate(data)
    testcase.data = data
    testcase.directory = tempfile.TemporaryDirectory(prefix="llmrouter-staging-")
    testcase.addClassCleanup(testcase.directory.cleanup)
    root = Path(testcase.directory.name)
    (root / "litellm_patches.py").symlink_to(routerctl.ROOT / "litellm_patches.py")
    config = root / "config.yaml"
    module.atomic_write(config, yaml.safe_dump(module.build_litellm_config(data, module.resolve(data))))
    log = (root / "proxy.log").open("w+")
    testcase.addClassCleanup(log.close)
    testcase.process = subprocess.Popen([str(routerctl.ROOT / ".venv/bin/litellm"), "--config", str(config),
                                         "--host", "127.0.0.1", "--port", str(data["router"]["port"])], cwd=routerctl.ROOT,
                                        env={**os.environ, "PYTHONPATH": str(routerctl.ROOT), "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                                             **routerctl.vision_environment(module, data)},
                                        stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    testcase.addClassCleanup(stop_proxy, testcase)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if testcase.process.poll() is not None:
            raise RuntimeError("Staging proxy failed: " + (root / "proxy.log").read_text()[-5000:])
        if routerctl.ready(data):
            return
        time.sleep(0.2)
    raise RuntimeError("Staging proxy readiness timed out")


class ProxyIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.requests = []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                cls.requests.append((self.path, payload))
                if self.path.startswith("/primary"):
                    body = {"type": "error", "error": {"type": "rate_limit_error", "code": "1308", "message": "Usage limit reached for 5 hour"}}
                    reply(self, 429, body)
                    return
                if self.path.startswith("/fallback") and "vision-provider-rate-limit-fixture" in json.dumps(payload):
                    reply(self, 429, {"type": "error", "error": {"type": "rate_limit_error", "message": "quota"}})
                    return
                if self.path.startswith("/vision"):
                    reply(self, 200, {"id": "vision-fixture", "object": "chat.completion", "created": 0,
                                     "model": "vision-fixture", "choices": [{"index": 0, "message": {"role": "assistant", "content": "Vision OK"}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
                    return
                response = {"id": "msg_fixture", "type": "message", "role": "assistant", "model": "deepseek-flash",
                            "content": [{"type": "thinking", "thinking": "fixture reasoning", "signature": "fixture-signature"},
                                        {"type": "text", "text": "Fallback OK"}],
                            "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 20, "output_tokens": 3}}
                if not payload.get("stream"):
                    reply(self, 200, response)
                    return
                events = [{"type": "message_start", "message": {**response, "content": [], "stop_reason": None}},
                          {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                          {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "fixture reasoning"}},
                          {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "fixture-signature"}},
                          {"type": "content_block_stop", "index": 0},
                          {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
                          {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Fallback OK"}},
                          {"type": "content_block_stop", "index": 1},
                          {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 3}},
                          {"type": "message_stop"}]
                body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        provider_url = serve(cls, Provider)
        cls.data = {
            "providers": {"primary": {"api_base": provider_url + "/primary", "api_key": "primary-fixture"},
                          "fallback": {"api_base": provider_url + "/fallback", "api_key": "fallback-fixture"},
                          "vision": {"api_base": provider_url + "/vision/v1", "api_key": "primary-fixture"}},
            "backends": {"glm-fixture": {"provider": "primary"}, "deepseek-flash": {"provider": "fallback"},
                         "vision-fixture": {"provider": "vision", "litellm_provider": "openai"}},
            "tiers": {"opus": "glm-fixture", "sonnet": "glm-fixture", "haiku": "deepseek-flash"},
            "vision": {"backend": "deepseek-flash", "fallback": "vision-fixture"},
            "router": {"master_key": "sk-staging-fixture", "host": "127.0.0.1",
                       "fallbacks": {"opus": "haiku", "sonnet": "haiku"}},
        }
        stage_proxy(cls, cls.data)

    def send(self, model, messages, stream=False):
        payload = {"model": model, "max_tokens": 32, "messages": messages, "stream": stream}
        if not stream:
            return routerctl.request(self.data, "/v1/messages", payload, timeout=20)
        request = urllib.request.Request(routerctl.base_url(self.data) + "/v1/messages", data=json.dumps(payload).encode(),
                                         headers={"Authorization": "Bearer sk-staging-fixture", "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read().decode()

    def test_01_alias_fallback_and_mcp_history(self):
        response = self.send("claude-opus-4-8", mcp_history())
        self.assertEqual(response["content"][-1]["text"], "Fallback OK")
        self.assertEqual(sum(path.startswith("/primary") for path, payload in self.requests), 1)
        blocks = self.requests[-1][1]["messages"][1]["content"]
        self.assertTrue(all(block["type"] == "text" for block in blocks))

    def test_02_streaming_fallback_and_shared_quota(self):
        response = self.send("sonnet", mcp_history(), stream=True)
        self.assertIn("Fallback OK", response)
        self.assertIn("message_stop", response)
        self.assertEqual(sum(path.startswith("/primary") for path, payload in self.requests), 1)

    def test_03_thinking_rehydrated_by_actual_callback(self):
        messages = [{"role": "user", "content": "cache fixture nonstream"}]
        self.send("haiku", messages)
        time.sleep(0.5)
        history = messages + [{"role": "assistant", "content": "Fallback OK"}, {"role": "user", "content": "follow up"}]
        self.send("haiku", history)
        self.assertEqual(self.requests[-1][1]["messages"][1]["content"][0]["type"], "thinking")

    def test_04_streaming_thinking_rehydrated_by_actual_callback(self):
        messages = [{"role": "user", "content": "cache fixture streaming"}]
        self.send("haiku", messages, stream=True)
        time.sleep(0.5)
        history = messages + [{"role": "assistant", "content": [{"type": "text", "text": "Fallback OK"}]},
                              {"role": "user", "content": "follow up"}]
        self.send("haiku", history)
        self.assertEqual(self.requests[-1][1]["messages"][1]["content"][0]["type"], "thinking")

    def test_05_vision_nested_in_tool_result(self):
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                              "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN1cAAAAASUVORK5CYII="}}
        messages = [{"role": "assistant", "content": [{"type": "tool_use", "id": "call", "name": "image", "input": {}}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": [image]}]}]
        response = self.send("opus", messages)
        self.assertEqual(response["content"][-1]["text"], "Fallback OK")
        self.assertTrue(self.requests[-1][0].startswith("/fallback"))
        self.assertEqual(self.requests[-1][1]["messages"][-1]["content"][0]["content"], [image])

    def test_06_vision_fallback_and_historical_mcp_image(self):
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "fixture"}}
        messages = mcp_history()
        messages[1]["content"][2]["content"].append(image)
        messages[-1]["content"] = "vision-provider-rate-limit-fixture"
        response = self.send("opus", messages)
        self.assertEqual(response["content"][-1]["text"], "Vision OK")
        self.assertTrue(self.requests[-1][0].startswith("/vision"))
        primary = next(payload for path, payload in reversed(self.requests) if path.startswith("/fallback"))
        self.assertTrue(any(block.get("type") == "image" for block in primary["messages"][-1]["content"]))
        self.assertFalse(any(block.get("type") == "image" for block in primary["messages"][1]["content"]))

    def test_07_large_vision_context_is_preserved(self):
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "fixture"}}
        text = "historial " * 30000
        messages = [{"role": "user", "content": [{"type": "text", "text": text}, image]}]
        self.send("opus", messages)
        sent = self.requests[-1][1]["messages"][-1]["content"]
        self.assertEqual(sent[0]["text"], text)
        self.assertEqual(sent[1], image)

    def test_08_count_tokens_stays_local(self):
        payload = {"model": "opus", "system": "fixture",
                   "tools": [{"name": "read", "description": "lee un archivo",
                              "input_schema": {"type": "object", "properties": {}}}],
                   "messages": [{"role": "user", "content": "Contá el contexto."}]}
        log = Path(self.directory.name, "proxy.log")
        offset, before = log.stat().st_size, len(self.requests)
        response = routerctl.request(self.data, "/v1/messages/count_tokens", payload, timeout=20)
        self.assertGreater(response["input_tokens"], 0)
        self.assertEqual(len(self.requests), before)
        self.assertNotIn("anthropic.com", log.read_bytes()[offset:].decode(errors="replace"))


class VisionChainIntegrationTests(unittest.TestCase):
    """Con imagenes cada tier sale por su propio modelo de z.ai; si z.ai lo
    rechaza, el pedido cae a DeepSeek con la imagen intacta."""
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "fixture"}}
    served = {"zaifull": "served by full", "zaiflash": "served by flash", "deepseek": "served by deepseek"}

    @classmethod
    def setUpClass(cls):
        cls.requests = []
        served = cls.served

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                cls.requests.append((self.path, payload))
                if self.path.startswith("/zai") and "zai-without-window-fixture" in json.dumps(payload):
                    reply(self, 400, ZAI_WINDOW_ERROR)
                    return
                text = served[self.path.split("/")[1]]
                reply(self, 200, {"id": "msg_fixture", "type": "message", "role": "assistant", "model": text,
                                  "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                                  "stop_sequence": None, "usage": {"input_tokens": 20, "output_tokens": 3}})

        provider_url = serve(cls, Provider)
        cls.data = {
            "providers": {"zai-full": {"api_base": provider_url + "/zaifull", "api_key": "zai-fixture"},
                          "zai-flash": {"api_base": provider_url + "/zaiflash", "api_key": "zai-fixture"},
                          "deepseek": {"api_base": provider_url + "/deepseek", "api_key": "deepseek-fixture"}},
            "backends": {"glm-full": {"provider": "zai-full"}, "glm-flash": {"provider": "zai-flash"},
                         "deepseek-flash": {"provider": "deepseek"}},
            "tiers": {"opus": "glm-full", "sonnet": "glm-flash", "haiku": "glm-flash"},
            "vision": {"backend": "glm-full", "fallback": "deepseek-flash", "flash": {"backend": "glm-flash"}},
            "router": {"master_key": "sk-staging-fixture", "host": "127.0.0.1",
                       "fallbacks": {"opus": "haiku", "sonnet": "haiku"}},
        }
        stage_proxy(cls, cls.data)

    def send(self, model, content):
        return routerctl.request(self.data, "/v1/messages", {"model": model, "max_tokens": 32, "messages": [
            {"role": "user", "content": content}]}, timeout=20)

    def test_01_images_stay_on_the_tier_model(self):
        for model, expected in (("opus", "served by full"), ("claude-opus-4-8", "served by full"),
                                ("sonnet", "served by flash"), ("haiku", "served by flash")):
            with self.subTest(model=model):
                response = self.send(model, [self.image, {"type": "text", "text": "hola"}])
                self.assertEqual(response["content"][0]["text"], expected)
        self.assertEqual(self.send("sonnet", "hola")["content"][0]["text"], "served by flash")
        self.assertFalse(any(path.startswith("/deepseek") for path, payload in self.requests))

    def check_fallback(self, model, primary):
        before = len(self.requests)
        response = self.send(model, [self.image, {"type": "text", "text": "zai-without-window-fixture"}])
        self.assertEqual(response["content"][0]["text"], "served by deepseek")
        attempted = [path for path, payload in self.requests[before:]]
        self.assertEqual([path.split("/")[1] for path in attempted], [primary, "deepseek"])
        self.assertEqual(self.requests[-1][1]["messages"][-1]["content"][0], self.image)

    def test_02_full_chain_falls_back_to_deepseek(self):
        self.check_fallback("opus", "zaifull")

    def test_03_flash_chain_falls_back_to_deepseek(self):
        self.check_fallback("sonnet", "zaiflash")


if __name__ == "__main__":
    unittest.main()
