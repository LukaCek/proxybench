import io
import json
import time
import unittest
from unittest.mock import patch
import proxybench as pb
import proxybench_reliability as rel

def data(obj):
    return b"data: "+json.dumps(obj).encode()+b"\n\n"

CONTENT=data({"choices":[{"delta":{"content":"42"}}]})
DONE=b"data: [DONE]\n\n"
USAGE=data({"choices":[],"usage":{"completion_tokens":1,"prompt_tokens":4}})

class ReliabilityTests(unittest.TestCase):
    def config(self, **kw):
        return pb.build_config({"api_key":"test-key","models":["local/a","local/b"],
            "levels":["trivial","long","context"],"total":20,"mode":"realistic",
            "duration":60,"shape":"mixed","seed":42,"stream":True,**kw})

    def test_seed_repeats_prompt_and_schedule(self):
        cfg=self.config()
        a,b=pb.make_tasks(cfg),pb.make_tasks(cfg)
        self.assertEqual(a,b)
        self.assertNotEqual(a,pb.make_tasks(self.config(seed=43)))
        self.assertEqual(pb.plan_hash(cfg,pb.make_plan(a)),pb.plan_hash(cfg,pb.make_plan(b)))
        self.assertEqual(cfg["timeout"],600)

    def test_seed_validation(self):
        for seed in (-1, True, 2**32, 1.5, "invalid"):
            with self.subTest(seed=seed),self.assertRaises(pb.ConfigError):
                self.config(seed=seed)
        self.assertEqual(self.config(seed=0)["seed"],0)

    def test_heartbeat_usage_and_terminal(self):
        out={}
        rel.read_sse(io.BytesIO(b": waiting\n\n"+CONTENT+USAGE+DONE),out,lambda:False,time.perf_counter())
        self.assertTrue(out["stream_done"])
        self.assertEqual(out["heartbeat_count"],1)
        self.assertEqual(out["completion_tokens"],1)
        self.assertEqual(out["usage_source"],"provider_usage")
        self.assertIsNotNone(out["ttft_ms"])

    def test_invalid_streams(self):
        cases=[
            (CONTENT,"interrupted_stream"),
            (DONE,"empty_response"),
            (b": waiting\n\n"+DONE,"empty_response"),
            (b"data: malformed\n\n","invalid_sse"),
            (CONTENT+data({"error":{"code":"wait_timeout","status":503}}),"sse_error"),
            (b'data: {"choices":[]}\n\n',"invalid_sse"),
            (data({"choices":[{"delta":{"reasoning":"thinking"}}]})+DONE,"empty_response"),
            (b"data: "+b"x"*(rel.MAX_EVENT+1),"response_too_large"),
        ]
        for body,kind in cases:
            with self.subTest(kind=kind):
                out={}
                with self.assertRaises(rel.ResponseFailure) as e:
                    rel.read_sse(io.BytesIO(body),out,lambda:False,time.perf_counter())
                self.assertEqual(e.exception.kind,kind)

    def test_estimates_and_actual_are_separate(self):
        out={}
        rel.read_sse(io.BytesIO(CONTENT+DONE),out,lambda:False,time.perf_counter())
        self.assertIsNone(out["completion_tokens"])
        self.assertEqual(out["completion_tokens_estimated"],1)
        rel.apply_usage(out,{"completion_tokens":0},"42",{"predicted_n":2,"predicted_ms":100})
        self.assertEqual(out["completion_tokens"],2)
        self.assertEqual(out["tokens_per_s"],20)
        self.assertIsNone(out["completion_tokens_estimated"])

    def test_json_response(self):
        out={}
        rel.read_json_completion(io.BytesIO(json.dumps({"choices":[{"message":{"content":"hello"}}],"usage":{"completion_tokens":2}}).encode()),out)
        self.assertEqual(out["completion_tokens"],2)
        with self.assertRaises(rel.ResponseFailure):
            rel.read_json_completion(io.BytesIO(b'{"choices":[]}'),{})

    def test_http_classification(self):
        self.assertEqual(rel.classify_http(524,b"")[0],"edge_timeout")
        self.assertEqual(rel.classify_http(503,b'{"detail":"Compute queue wait timeout"}')[0],"queue_timeout")

    def runner(self,cfg):
        r=pb.Runner(); r.cfg=cfg; r.run_id="test-run"; r.plan_sha256="a"*64
        return r

    def test_one_dispatch_and_valid_stream(self):
        cfg=self.config();r=self.runner(cfg)
        task=pb.make_tasks(cfg)[0]
        class Response(io.BytesIO):
            status=200
            def getheader(self,k): return {"content-type":"text/event-stream","x-request-id":"proxy-id","cf-ray":"edge-id"}.get(k)
        class Connection:
            calls=0
            def request(self,method,path,body,headers):
                self.calls+=1
                self.payload=json.loads(body)
            def getresponse(self):
                return Response(b": wait\n\n"+CONTENT+USAGE+DONE)
            def close(self): pass
        c=Connection()
        with patch.object(r,"_new_conn",return_value=c): r._run_task(task,cfg,{"conn":None})
        out=r.results[0]
        self.assertEqual(c.calls,1)
        self.assertEqual(c.payload["stream_options"],{"include_usage":True})
        self.assertTrue(out["ok"])
        self.assertEqual(out["completion_tokens"],1)
        self.assertEqual(out["heartbeat_count"],1)
        self.assertEqual(out["request_id"],"proxy-id")
        self.assertEqual(out["cf_ray"],"edge-id")

    def test_reasoning_isolated_per_run_and_proxy_evidence(self):
        class Response(io.BytesIO):
            status = 200

            def getheader(self, key):
                return {"content-type": "text/event-stream",
                        "x-simpleai-reasoning-effort": "xhigh"}.get(key)

        class Connection:
            def request(self, method, path, body, headers):
                self.payload = json.loads(body)
                self.headers = headers

            def getresponse(self):
                usage = data({"choices": [], "usage": {"completion_tokens": 9,
                    "completion_tokens_details": {"reasoning_tokens": 4}}})
                return Response(CONTENT + usage + DONE)

            def close(self):
                pass

        for effort in ("high", "low", "xhigh"):
            cfg = self.config(models=["codex"], reasoning_effort=effort)
            runner = self.runner(cfg)
            conn = Connection()
            with patch.object(runner, "_new_conn", return_value=conn):
                runner._run_task(pb.make_tasks(cfg)[0], cfg, {"conn": None})
            self.assertEqual(conn.payload["reasoning_effort"], effort)
            self.assertNotIn("think", conn.payload)
            self.assertEqual(conn.headers["X-SimpleAI-Diagnostics"], "reasoning")
            row = runner.results[0]
            self.assertEqual(row["reasoning_tokens"], 4)
            self.assertEqual(row["sent_reasoning_effort"], "xhigh")
            self.assertEqual(row["reasoning_verification"], "match" if effort == "xhigh" else "different")
            self.assertEqual(rel.public_config(cfg)["reasoning_effort"], effort)

    def test_reasoning_config_validation_before_dispatch(self):
        with self.assertRaises(pb.ConfigError):
            self.config(models=["local/a", "codex"], reasoning_effort="high")
        with self.assertRaises(pb.ConfigError):
            self.config(models=["codex"], reasoning_effort="hyperlow")
        self.assertIsNone(self.config()["reasoning_effort"])

    def test_one_dispatch_on_connection_reset(self):
        cfg=self.config();r=self.runner(cfg);task=pb.make_tasks(cfg)[0]
        class Connection:
            calls=0
            def request(self,*a,**k): self.calls+=1
            def getresponse(self): raise ConnectionResetError("ambiguous")
            def close(self): pass
        c=Connection()
        with patch.object(r,"_new_conn",return_value=c): r._run_task(task,cfg,{"conn":None})
        self.assertEqual(c.calls,1)
        self.assertFalse(r.results[0]["ok"])
        self.assertTrue(r.results[0]["dispatch_uncertain"])

    def test_export_contains_every_run_once(self):
        cfg=self.config();r=self.runner(cfg)
        r.results=[{"id":"one","run_id":r.run_id}];r.suite_archive=[r._export_run()]
        r.run_id="second";r.results=[{"id":"two","run_id":r.run_id}]
        out=r.export_snapshot()
        self.assertEqual([x["id"] for x in out["results"]],["one","two"])
        self.assertNotIn("test-key",json.dumps(out))
        r.suite_archive.append(r._export_run())
        self.assertEqual(len(r.export_snapshot()["results"]),2)

    def test_http_compute_error_header(self):
        cfg=self.config()
        runner=self.runner(cfg)
        task=pb.make_tasks(cfg)[0]
        class Response(io.BytesIO):
            status=502
            def getheader(self,k):
                return {"x-request-id":"a"*32,"x-compute-error":"worker_runtime_not_ready"}.get(k)
        class Connection:
            def request(self,*a,**kw): pass
            def getresponse(self):
                return Response(b'{"detail":"Compute inference worker runtime not ready"}')
            def close(self): pass
        with patch.object(runner,"_new_conn",return_value=Connection()):
            runner._run_task(task,cfg,{"conn":None})
        out=runner.results[0]
        self.assertFalse(out["ok"])
        self.assertEqual(out["request_id"],"a"*32)
        self.assertEqual(out["error_code"],"worker_runtime_not_ready")
        self.assertEqual(out["dispatch_attempts"],1)
