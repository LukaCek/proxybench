"""Real-browser regression with a local fake API; no inference requests."""
from pathlib import Path
import json
from playwright.sync_api import sync_playwright, expect

html=Path(__file__).resolve().parents[1].joinpath("ui.html").read_text()
cfg={"base_url":"https://test.invalid/v1","has_env_key":True,"max_requests":500,
     "models":["codex-a","codex-b"],"levels":[{"id":"trivial","label":"Trivial","weight":40,"max_tokens":24},
       {"id":"long","label":"Long","weight":10,"max_tokens":400},
       {"id":"context","label":"Context","weight":5,"max_tokens":120}]}
requests=[]
snapshot={}
def route(r):
    path=r.request.url.split("test.invalid",1)[-1]
    if path=="/":
        r.fulfill(status=200,content_type="text/html",body=html)
    elif path=="/api/config":
        r.fulfill(json=cfg)
    elif path=="/api/start":
        body=r.request.post_data_json
        requests.append(body)
        r.fulfill(json={"suite_id":"suite-test","tests":len(body["tests"])} if "tests" in body else {"run_id":"run-test","total":body["total"]})
    elif path=="/api/export":
        r.fulfill(json=snapshot)
    elif path=="/api/state":
        r.fulfill(json={})
    else:
        r.fulfill(status=200,body="")
with sync_playwright() as p:
    browser=p.chromium.launch()
    page=browser.new_page(viewport={"width":1280,"height":900})
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.route("https://test.invalid/**",route)
    page.goto("https://test.invalid/")
    expect(page.locator('[data-field="models"] input')).to_have_count(2)
    expect(page.locator("#run-btn")).to_have_text("Run test")
    expect(page.locator("#suite")).to_have_count(0)
    first=page.locator("[data-test-editor]").first
    first.locator('[data-field="total"]').fill("10")
    first.locator('[data-mode="paced"]').click()
    first.locator('[data-field="concurrency"]').fill("2")
    first.locator('[data-field="stream"]').check()
    first.locator('[data-field="reasoning_effort"]').select_option("high")
    page.locator("#add-test").click()
    expect(page.locator("[data-test-editor]")).to_have_count(2)
    second=page.locator("[data-test-editor]").nth(1)
    expect(second.locator('[data-field="total"]')).to_have_value("10")
    second.locator('[data-field="total"]').fill("30")
    second.locator('[data-field="reasoning_effort"]').select_option("low")
    second.locator('[data-mode="realistic"]').click()
    second.locator('[data-field="duration"]').fill("100")
    second.locator('[data-field="models"] input').nth(1).uncheck()
    second.locator('[data-field="levels"] [data-level="context"]').click()
    expect(first.locator('[data-field="total"]')).to_have_value("10")
    expect(first.locator('[data-field="models"] input').nth(1)).to_be_checked()
    expect(first.locator('[data-field="levels"] [data-level="context"]')).to_have_attribute("aria-pressed","false")
    expect(page.locator("#run-btn")).to_have_text("Run 2 tests")
    page.reload()
    expect(page.locator("[data-test-editor]")).to_have_count(2)
    expect(page.locator("[data-test-editor]").nth(1).locator('[data-field="total"]')).to_have_value("30")
    page.locator("#add-test").click()
    page.locator("[data-test-editor]").last.locator("[data-remove-test]").click()
    expect(page.locator("[data-test-editor]")).to_have_count(2)
    page.locator("#run-btn").click()
    expect(page.locator("#run-btn")).to_be_disabled()
    assert len(requests)==1,requests
    tests=requests[0]["tests"]
    assert tests[0]["total"]==10 and tests[0]["concurrency"]==2
    assert tests[1]["total"]==30 and tests[1]["mode"]=="realistic" and tests[1]["duration"]==100
    assert tests[1]["models"]==["codex-a"] and "context" in tests[1]["levels"]
    assert all(t["seed"]==42 and t["stream"] for t in tests)
    assert [t["reasoning_effort"] for t in tests] == ["high", "low"]
    assert all("api_key" not in t for t in tests)
    snapshot.update({"suite":{"id":"suite-test","running":False,"tests":[{"index":0,"name":"Test 1"},{"index":1,"name":"Test 2"}],"runs":[{"index":0,"status":"done"},{"index":1,"status":"done"}]},
        "results":[{"id":"a","seq":5,"test_index":0,"model":"codex-a","level":"trivial","ok":True,"status":200,"preview":"alpha","finished_at":1},
                   {"id":"b","seq":3,"test_index":1,"model":"codex-a","level":"long","ok":True,"status":200,"preview":"beta","finished_at":2}]})
    page.evaluate("""() => { state.suite={...state.suite,id:'suite-test',tests:[{index:0,name:'Test 1'},{index:1,name:'Test 2'}],runs:[],total:2,running:true}; handleEvent({type:'suite_finished',suite_id:'suite-test',runs:[{index:0,status:'done'},{index:1,status:'done'}]}); }""")
    expect(page.locator("#result-test")).to_have_value("all")
    expect(page.locator("#tab-requests")).to_contain_text("alpha")
    expect(page.locator("#tab-requests")).to_contain_text("beta")
    expect(page.locator("#tab-requests")).to_contain_text("1.5")
    page.locator("#result-test").select_option("0")
    expect(page.locator("#tab-requests")).to_contain_text("alpha")
    expect(page.locator("#tab-requests")).not_to_contain_text("beta")
    assert not errors,errors
    browser.close()
print("Visual builder browser regression passed")
