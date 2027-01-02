"""Optional local browser smoke: python tests/browser_smoke.py (Chromium + Playwright).
Serves the built bundle against synthetic V10 responses only; no real backend.
"""
import base64
import json
import os
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
KEY = "mock-key-" + "x" * 32
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j7U0AAAAASUVORK5CYII=")
author = dict(id="19", name="测试作者", account="author", description="测试简介", avatar_url="/api/library/authors/19/avatar",
              discovery_type="related_follow", counts=dict(novel=2, illust=1, manga=1, ugoira=0, novel_series=1, manga_series=1))
prefs = dict(restrict_mode="public", enabled=False, include_novel=True, include_illust=False, editable=True, related_discovery_state="not_requested")
novel = dict(id=8, pixiv_id="123", kind="novel", type="novel", title="测试小说", author_name=author["name"],
             author_id=author["id"], current_version=2, accessible=True, page_count=1, cover_url=None)
manga = dict(id=9, pixiv_id="456", kind="illust", type="manga", title="测试漫画", author_name=author["name"],
             author_id=author["id"], current_version=1, accessible=True, page_count=3, cover_url="/media/illust/456/versions/1/1")
series = dict(id=10, pixiv_id="777", type="novel", title="测试合集", author_name=author["name"],
              author_id=author["id"], published_total=2, is_completed=False, cover_url=None)
sync = dict(initialized=True, archive_mounted=True, sync_paused=False, sync_rollout_enabled=True,
            compression_rollout_enabled=True, original_reclaim_enabled=True, workers_running=7,
            archive_queue=dict(queued=12, running=2, delayed=1), auxiliary_accounts=dict(configured=4,busy=1,auth_cooldown=0),
            secondary_images_ready=True, secondary_images_enabled=True, secondary_images_reason="allowed")
compression = dict(paused=False, normal=2, backfill=4, running=1, delayed=0, failed=1)
calls=[]; unknown=[]; errors=[]
requeue_count=0; stat_count=0

class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

def mock(route):
    global requeue_count, stat_count
    req=route.request
    u=urlsplit(req.url); p=u.path; q=parse_qs(u.query); method=req.method
    calls.append((method,p,q))
    assert req.headers.get("x-api-key")==KEY, p
    def send(body, status=200, headers=None):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body), headers=headers)
    if p.startswith("/media/") or p==author["avatar_url"]:
        return route.fulfill(status=200,content_type="image/png",body=PNG)
    if p=="/api/auth/check": return send({"authenticated":True})
    if p=="/api/sync/status": return send(sync)
    if p=="/api/sync/remote/acknowledge":
        assert sync["sync_paused"] and req.post_data_json=={"reason":"challenge","reviewed":True}
        sync.update(remote_requests={"state":"ready","reason":None,"shared_cooldown_ms":0},sync_state="user_paused")
        return send(sync["remote_requests"])
    if p=="/api/monitor":
        active=dict(worker="archive_1",phase="downloading",account_id="11",pixiv_id="456",
                    work_type="manga",title="运行中的漫画",page_done=3,page_total=9,elapsed_seconds=5)
        compressed=dict(worker="compression_0",phase="compressing",file_id=44,filename="4.png",
                        work_type="manga",bytes_original=2000000,elapsed_seconds=2)
        return send(dict(observed_at=1800000000,active=[active,compressed],
            remote_requests=sync.get("remote_requests"),sync_state=sync.get("sync_state"),
            accounts=[dict(account_id="10",role="primary",auth_cooldown=None,tasks=[]),
                      dict(account_id="11",role="auxiliary",auth_cooldown=0,tasks=[active])],
            archive=dict(running=[dict(key="10:illust:456",pixiv_id="456",work_type="manga",attempts=0)],
                         queued=[],delayed=[dict(key="10:illust:789",pixiv_id="789",work_type="illust",
                         attempts=1,reason="secondary_images_not_ready",retry_at=1800000060)]),
            compression=dict(running=[dict(file_id=44,attempts=0)],normal=[],backfill=[],delayed=[]),
            recent=[dict(event_id="e1",worker="compression_1",outcome="compressed",file_id=45,
                         finished_at=1800000000,elapsed_seconds=4,bytes_original=2000000,bytes_compressed=1000000)]))
    if p in ("/api/sync/pause","/api/sync/resume"):
        sync["sync_paused"]=p.endswith("pause")
        if sync.get("remote_requests",{}).get("state")!="manual_pause":sync["sync_state"]="user_paused" if sync["sync_paused"] else "running"
        return send({"paused":sync["sync_paused"]})
    if p=="/api/library/authors": return send({"items":[author],"next_cursor":None})
    if p=="/api/library/authors/19": return send(author)
    if p=="/api/sync/authors/19": return send({"author_id":"19","subscriptions":[prefs]})
    if p=="/api/sync/authors/19/public" and method=="PATCH":
        prefs.update(req.post_data_json);return send(prefs)
    if p=="/api/library/works":
        assert q["kind"][0] in ("novel","illust","manga","ugoira")
        return send({"items":[manga if q["kind"]==["manga"] else novel],"next_cursor":None})
    if p=="/api/library/series": return send({"items":[series],"next_cursor":None})
    if p=="/api/library/series/novel/777":
        return send(dict(series,chapters=[dict(pixiv_id="123",work_id=8,order=1,status="archived",title=novel["title"],accessible=True,kind="novel"),dict(pixiv_id="124",work_id=None,order=2,status="missing",title=None,accessible=False,kind=None)],next_cursor=None))
    if p=="/api/library/works/novel/123":
        return send(dict(novel,version=int(q.get("version",["2"])[0]),tags=["测试标签"],files=[]))
    if p=="/api/library/works/novel/123/history":
        return send({"items":[{"version":1,"title":"旧标题","archived_at":"2026-12-01"}],"next_cursor":None})
    if p=="/api/library/novels/123/body":
        return route.fulfill(status=200,content_type="text/plain; charset=utf-8",body="正文测试 版本"+q["version"][0])
    if p=="/api/library/works/illust/456":
        return send(dict(manga,version=1,tags=[],files=[dict(id=1,file_type="image",filename="0.png",download_url=manga["cover_url"],size_bytes=len(PNG))]))
    if p=="/api/resources":
        return send({"items":[dict(resource_type="novel",resource_id="123",scope="primary:10",status="missing",title="测试失效",archived=True,dispatchable=True,failure_count=2,missing_count=1)],"next_offset":None})
    if p=="/api/resources/requeue":
        requeue_count+=1
        if requeue_count==1:return send(dict(outcome="full",queued=1,duplicate=0,scanned=1,next_cursor={"kind":"novel","id":"123"}))
        assert q["after_id"]==["123"]
        return send(dict(outcome="complete",queued=1,duplicate=0,scanned=1,next_cursor=None))
    if p=="/api/compression/status": return send(compression)
    if p in ("/api/compression/pause","/api/compression/resume"):
        compression["paused"]=p.endswith("pause");return send({"paused":compression["paused"]})
    if p=="/api/compression/failures":return send(dict(items=[dict(file_id=4,reason="TestHold")],next_cursor=0))
    if p=="/api/compression/failures/4/retry":return send({"requeued":True})
    if p=="/api/compression/audit":return send(dict(items=[dict(file_id=4,state="verified")],next_cursor=4,end=True,busy=False))
    if p=="/api/library/stats":
        stat_count+=1
        if stat_count==1:return send({"detail":"准备中"},503,{"Retry-After":"1"})
        return send(dict(works_total=3,authors=1,series=1,tags=1,versions=4,works_by_type={"novel":2,"manga":1},standalone_by_type={"novel":1,"manga":1},chapters_by_type={"novel":1,"manga":0},works_by_status={"active":3},measured_at="2027-01-02",stale=False))
    if p=="/api/library/stats/storage":return send(dict(registered_files=4,registered_original_bytes=1024,current_files=3,current_original_bytes=768,historical_files=1,historical_original_bytes=256,measured_at="2027-01-02",stale=False))
    unknown.append(p);return send({"detail":"Unknown smoke endpoint"},404)

def main():
    server=ThreadingHTTPServer(("127.0.0.1",0),partial(Quiet,directory=str(ROOT/"dist")))
    threading.Thread(target=server.serve_forever,daemon=True).start()
    try:
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM"),args=["--no-sandbox"])
            page=browser.new_page(viewport={"width":1280,"height":900})
            page.on("pageerror",lambda e:errors.append(str(e)))
            page.on("dialog",lambda d:d.accept())
            page.route("**/api/**",mock);page.route("**/media/**",mock)
            page.goto(f"http://127.0.0.1:{server.server_port}")
            page.get_by_label("API Key").fill(KEY);page.get_by_role("button",name="登录",exact=True).click()
            expect(page.get_by_role("heading",name="同步与队列")).to_be_visible()
            expect(page.get_by_text("运行中的漫画",exact=True).first).to_be_visible()
            expect(page.get_by_text("3 / 9 页已完成",exact=True)).to_be_visible()
            page.get_by_role("button",name="延迟重试",exact=True).click()
            expect(page.get_by_text("间接作者图片未开放",exact=False)).to_be_visible()
            page.get_by_role("button",name="一键暂停同步").click();expect(page.get_by_role("button",name="恢复同步")).to_be_visible()
            page.get_by_role("button",name="恢复同步").click();expect(page.get_by_role("button",name="一键暂停同步")).to_be_visible()
            # Remote challenge: normal resume disabled; explicit local acknowledgment
            # requires paused sync + drained remote work, and does not resume sync.
            sync.update(sync_paused=True,sync_state="challenge_paused",remote_requests={"state":"manual_pause","reason":"challenge","shared_cooldown_ms":0})
            sync["archive_queue"]["running"]=0
            page.get_by_role("button",name="刷新",exact=True).click()
            expect(page.get_by_role("heading",name="远端验证暂停")).to_be_visible()
            expect(page.get_by_role("button",name="恢复同步")).to_be_disabled()
            page.get_by_role("button",name="确认已处理远端暂停").click()
            expect(page.get_by_role("heading",name="已暂停")).to_be_visible()
            expect(page.get_by_role("button",name="恢复同步")).to_be_enabled()
            page.get_by_role("button",name="恢复同步").click()
            expect(page.get_by_role("heading",name="运行中")).to_be_visible()

            page.get_by_role("button",name="作者",exact=True).click();page.get_by_role("button",name="测试作者",exact=False).click()
            expect(page.get_by_text("测试简介")).to_be_visible();page.get_by_label("启用自动同步").click();expect(page.get_by_label("启用自动同步")).to_be_checked()
            page.get_by_role("button",name="小说作品").click();page.get_by_role("button",name="测试小说",exact=False).click()
            expect(page.get_by_text("正文测试 版本2")).to_be_visible()
            page.get_by_role("button",name="历史版本").click();page.get_by_role("button",name="查看",exact=True).click();expect(page.get_by_text("正文测试 版本1")).to_be_visible()
            page.get_by_role("button",name="当前版本").click();expect(page.get_by_text("正文测试 版本2")).to_be_visible()
            page.get_by_role("button",name="← 资料库").click();page.get_by_role("button",name="合集",exact=True).click();page.get_by_role("button",name="测试合集",exact=False).click()
            expect(page.get_by_role("button",name="第 2 章 #124")).to_be_disabled()
            page.get_by_role("button",name="第 1 章 测试小说").click();expect(page.get_by_text("正文测试 版本2")).to_be_visible()
            page.get_by_role("button",name="下一章").first.click();expect(page.get_by_text("相邻章节尚不可阅读",exact=False)).to_be_visible()
            page.get_by_role("button",name="资料库",exact=True).click();page.get_by_role("button",name="漫画",exact=True).click();page.get_by_role("button",name="测试漫画",exact=False).click()
            expect(page.get_by_role("button",name="放大插图")).to_be_visible()
            page.get_by_role("button",name="失效资源",exact=True).click();page.get_by_role("button",name="一键重新放入队列").click()
            expect(page.get_by_role("button",name="从上次断点继续")).to_be_visible();page.get_by_role("button",name="从上次断点继续").click()
            expect(page.get_by_role("status")).to_contain_text("本批处理完成")
            page.get_by_role("button",name="压缩管理",exact=True).click();page.get_by_role("button",name="暂停压缩").click();expect(page.get_by_role("button",name="恢复压缩")).to_be_visible()
            expect(page.get_by_text("4.png",exact=True)).to_be_visible()
            expect(page.get_by_text("节省 50.0%",exact=False)).to_be_visible()
            page.get_by_role("button",name="读取失败任务").click();expect(page.get_by_text("TestHold")).to_be_visible();page.get_by_role("button",name="重试",exact=True).click()
            page.get_by_role("button",name="开始审计").click();expect(page.get_by_text("verified",exact=True)).to_be_visible()
            page.get_by_role("button",name="资源统计",exact=True).click();expect(page.get_by_text("作品总数")).to_be_visible(timeout=8000)
            page.get_by_role("button",name="文件登记统计").click();expect(page.get_by_text("非真实磁盘占用",exact=False)).to_be_visible()
            page.set_viewport_size({"width":390,"height":844})
            page.get_by_role("button",name="资料库",exact=True).click();expect(page.get_by_role("heading",name="我的资料库")).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth+1"),"mobile horizontal overflow"
            page.get_by_role("button",name="退出",exact=True).click();expect(page.get_by_role("heading",name="连接私人资料库")).to_be_visible()
            assert not unknown,unknown
            assert not errors,errors
            print(f"Browser smoke passed: desktop/mobile, {len(calls)} authenticated mock requests")
            browser.close()
    finally:
        server.shutdown();server.server_close()

if __name__=="__main__":
    main()
