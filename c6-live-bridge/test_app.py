import io
import json
from email.message import Message
import tempfile
import threading
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class StubGateway:
    def __init__(self): self.calls=[]; self.fail=False; self.endpoint_online=True
    def request(self, path, method="GET", body=None, content_type=None):
        self.calls.append((method,path,body,content_type))
        if self.fail: raise OSError("offline")
        if path.startswith("/api/snapshot"):
            status={"wifi_up":True,"endpoint_online":self.endpoint_online,"endpoint_uptime_s":60 if self.endpoint_online else 0}
            events={"boot_id":1,"after":0,"next":2,"oldest":1,"lost":0,"events":[{"id":1,"stage":"confirmed"}]}
            return 200,"application/json",json.dumps({"status":status,"devices":{"zones":[]},"events":events}).encode()
        if path == "/api/config":
            return 200,"application/json",b'{"generation":1,"hash":123,"zones":[]}'
        if path == "/api/status":
            return 200,"application/json",json.dumps({"wifi_up":True,"endpoint_online":self.endpoint_online,"endpoint_uptime_s":60 if self.endpoint_online else 0}).encode()
        if path == "/api/endpoint/update":
            self.endpoint_online=False
            return 202,"application/json",b'{"status":"rebooting"}'
        if path == "/api/zigbee/update":
            return 202,"application/json",b'{"state":"rebooting"}'
        if path == "/api/zigbee/enroll":
            return 200,"application/json",b'{"enrolled":true}'
        return 200,"application/json",json.dumps({"after":0,"next":2,"oldest":1,"lost":0,"events":[{"id":1,"stage":"confirmed"}]}).encode()


class StubHomeAssistant(app.HomeAssistant):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs);self.calls=[];self.fail=False
    def request(self,method,path,body=None):
        self.calls.append((method,path,body))
        if self.fail: raise OSError("supervisor unreachable")
        if path=="/config": return json.dumps({"time_zone":"Europe/London","location_name":"Home"}).encode()
        return json.dumps({"sun":{"next_rising":"2026-10-26T06:52:00+00:00","next_setting":None},"lights":[
            {"entity_id":"light.kitchen","integration":"lutron_caseta","name":"Kitchen","state":"on","brightness":180,
             "color_temp_kelvin":3000,"area":"Kitchen","device_id":"abc","device":"Kitchen","serial":12345678,"zone_id":"1379"},
            {"entity_id":"light.bad","brightness":999,"color_temp_kelvin":"warm","serial":"","zone_id":"13 79"},"junk"]}).encode()


class AddonTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.gateway=StubGateway()
        self.archive=app.EventArchive(Path(self.tmp.name)/"events")
        self.panel=app.Panel(self.gateway,self.archive)
        self.ha=StubHomeAssistant("supervisor-token",["lutron_caseta","bad name!"])
    def tearDown(self): self.tmp.cleanup()

    def test_gateway_origin_and_token_validation(self):
        for url in ("http://user:pass@example.test","http://example.test/arbitrary","http://example.test/?x=1"):
            with self.assertRaises(ValueError): app.Gateway(url,"secret")
        with self.assertRaises(ValueError): app.Gateway("https://example.test","")

    def test_ingress_peer_validation_and_relative_frontend(self):
        handler=object.__new__(app.Handler)
        handler.client_address=("172.30.32.2",1234)
        self.assertTrue(handler.authenticated())
        handler.client_address=("192.168.1.20",1234)
        self.assertFalse(handler.authenticated())
        html=Path(__file__).with_name("index.html").read_text()
        self.assertIn("new URL('.',location.href)",html)
        self.assertNotIn("gateway_token",html)

    def collect(self, panel=None):
        panel=panel or self.panel
        panel.next_poll=0;panel.config_due=float("inf");panel.timezone_due=float("inf");panel.ketra_due=float("inf")
        return panel.archive_poll_once()

    def test_events_get_wall_clock_time_from_gateway_uptime(self):
        gateway=StubGateway()
        def snapshot(path, method="GET", body=None, content_type=None):
            events={"boot_id":7,"after":0,"next":3,"oldest":1,"lost":0,
                    "events":[{"id":1,"ts_ms":40000,"stage":"requested"},{"id":2,"stage":"applied"},{"id":3,"ts_ms":True}]}
            return 200,"application/json",json.dumps({"status":{"gateway_uptime_ms":50000},"devices":{"zones":[]},"events":events}).encode()
        gateway.request=snapshot
        panel=app.Panel(gateway,self.archive)
        with patch.object(app.time,"time",return_value=1_000_000.0):
            self.collect(panel)
        self.assertEqual(panel.boot_epoch_ms,1_000_000_000-50000)
        _,_,raw=panel.proxy("events",[("after","0")])
        body=json.loads(raw)
        self.assertEqual(body["boot_epoch_ms"],1_000_000_000-50000)
        self.assertEqual(body["events"][0]["wall_ms"],1_000_000_000-10000)
        self.assertNotIn("wall_ms",body["events"][1])
        self.assertNotIn("wall_ms",body["events"][2])
        archived=[json.loads(l) for f in (Path(self.tmp.name)/"events").glob("*.jsonl") for l in f.read_text().splitlines()]
        self.assertEqual(archived[0]["wall_ms"],1_000_000_000-10000)

    def test_only_fixed_paths_forward_and_event_cursor(self):
        self.collect()
        calls=len(self.gateway.calls)
        code,_,raw=self.panel.proxy("events",[("after","0")])
        self.assertEqual(code,200)
        self.assertEqual(json.loads(raw)["events"][0]["id"],1)
        self.assertEqual(self.panel.cursor,1)
        with self.assertRaises(KeyError):self.panel.proxy("/api/evil")
        with self.assertRaises(ValueError):self.panel.proxy("events",[("after","-1")])
        self.assertEqual(len(self.gateway.calls),calls)

    def test_event_boot_reset_rewinds_cursor_and_archive_dedup_is_boot_scoped(self):
        class BootGateway(StubGateway):
            def __init__(self):super().__init__();self.boot=1
            def request(self,*args,**kwargs):
                code,ct,raw=super().request(*args,**kwargs)
                data=json.loads(raw)
                if "events" in data:data["events"]["boot_id"]=self.boot
                return code,ct,json.dumps(data).encode()
        gw=BootGateway();panel=app.Panel(gw,self.archive)
        self.collect(panel);self.assertEqual((panel.boot_id,panel.cursor),(1,1))
        gw.boot=2;self.collect(panel)
        self.assertEqual((panel.boot_id,panel.cursor),(2,1))
        data=json.loads(panel.proxy("events",[("after","1"),("boot_id","1")])[2])
        self.assertTrue(data["reset"]);self.assertEqual(len(data["events"]),1)
        rows=[json.loads(line) for f in (Path(self.tmp.name)/"events").glob("*.jsonl") for line in f.read_text().splitlines()]
        self.assertEqual(len(rows),2)
        self.assertEqual({r["boot_id"] for r in rows},{1,2})

    def test_background_archive_poll_runs_without_dashboard_proxy(self):
        payload=self.collect()
        self.assertEqual(payload["events"][0]["id"],1)
        self.assertEqual((self.panel.archive_cursor,self.panel.cursor),(1,1))
        self.assertEqual(len(self.gateway.calls),1)
        rows=[json.loads(line) for f in (Path(self.tmp.name)/"events").glob("*.jsonl") for line in f.read_text().splitlines()]
        self.assertEqual(len(rows),1)
        self.assertTrue(rows[0]["ha_received_at"])

    def test_typed_report_fields_survive_snapshot_cache_and_archive(self):
        event={"schema_version":2,"id":1,"ts_ms":12000,"stage":"report-sent","zone":20,
               "requested":40,"confirmed":10000,"command_seq":0,"report_seq":40,
               "reported":10000,"reason":"command-settled","endpoint_ts_ms":0}
        class TypedGateway(StubGateway):
            def request(self,path,*args,**kwargs):
                code,ctype,raw=super().request(path,*args,**kwargs)
                data=json.loads(raw)
                if path.startswith("/api/snapshot"):
                    data["events"]["events"]=[event]
                return code,ctype,json.dumps(data).encode()
        self.panel.gateway=TypedGateway()
        self.collect()
        cached=json.loads(self.panel.proxy("events",[("after","0")])[2])["events"][0]
        self.assertEqual(cached,event)
        rows=[json.loads(line) for f in self.archive.root.glob("*.jsonl") for line in f.read_text().splitlines()]
        self.assertEqual(len(rows),1)
        self.assertEqual({k:rows[0][k] for k in event},event)
        self.assertEqual(rows[0]["boot_id"],1)

    def test_command_trace_survives_snapshot_cache_and_archive(self):
        event={"schema_version":2,"id":1,"ts_ms":524586,"stage":"report-sent","zone":3,"trace":2864434397,
               "requested":5000,"confirmed":5000,"command_seq":4,"report_seq":9,"reported":5000,"reason":"command-settled"}
        class TracedGateway(StubGateway):
            def request(self,path,*args,**kwargs):
                code,ctype,raw=super().request(path,*args,**kwargs)
                data=json.loads(raw)
                if path.startswith("/api/snapshot"):
                    data["events"]["events"]=[event]
                return code,ctype,json.dumps(data).encode()
        self.panel.gateway=TracedGateway()
        self.collect()
        cached=json.loads(self.panel.proxy("events",[("after","0")])[2])["events"][0]
        self.assertEqual(cached["trace"],2864434397)
        rows=[json.loads(line) for f in self.archive.root.glob("*.jsonl") for line in f.read_text().splitlines()]
        self.assertEqual(rows[0]["trace"],2864434397)

    def test_upload_limit_and_bytes_forward_exactly(self):
        self.assertEqual(app.MAX_FIRMWARE,786432)
        firmware=b"header\x00\xffimage"
        result=self.panel.proxy("update",body=firmware,content_type="application/octet-stream")
        self.assertEqual(result[0],202)
        self.assertEqual(self.gateway.calls[-1],("POST","/api/endpoint/update",firmware,"application/octet-stream"))
        handler=object.__new__(app.Handler)
        handler.headers={"Content-Length":str(app.MAX_FIRMWARE+1)}
        handler.rfile=io.BytesIO(b"x")
        with self.assertRaises(OverflowError): handler.read_body(app.MAX_FIRMWARE)

    def handler(self, peer="172.30.32.2", path="/"):
        h=object.__new__(app.Handler)
        h.client_address=(peer,1234);h.path=path;h.server=SimpleNamespace(panel=self.panel,html=b"ingress",ha=self.ha)
        h.headers=Message();h.rfile=io.BytesIO();h.results=[]
        h.reply=lambda code,value:h.results.append((code,value))
        h.send=lambda code,body,content_type="application/json":h.results.append((code,body,content_type))
        return h

    def test_handler_auth_route_and_cursor_validation(self):
        self.collect()
        h=self.handler(path="/api/status")
        h.do_GET()
        self.assertEqual(h.results[0][0],200)
        self.assertTrue(self.gateway.calls[-1][1].startswith("/api/snapshot"))
        denied=self.handler(peer="10.0.0.8",path="/api/status")
        denied.do_GET()
        self.assertEqual(denied.results[0][0],403)
        invalid=self.handler(path="/api/events?after=-1")
        invalid.do_GET()
        self.assertEqual(invalid.results[0][0],400)
        blocked=self.handler(path="/api/status?url=http://attacker")
        blocked.do_GET()
        self.assertEqual(blocked.results[0][0],404)

    def test_handler_serves_page_scripts_only(self):
        for name in ("cca.js","live.js"):
            h=self.handler(path="/"+name);h.do_GET()
            self.assertEqual(h.results[0][0],200);self.assertEqual(h.results[0][2],"text/javascript; charset=utf-8")
            self.assertEqual(h.results[0][1],Path(app.__file__).with_name(name).read_bytes())
        for path in ("/app.py","/live.js/../app.py","/test_ui.js"):
            h=self.handler(path=path);h.do_GET();self.assertNotEqual(h.results[0][0],200,path)

    def test_decoder_asset_is_served_only_through_ingress(self):
        handler=self.handler(path="/cca-decoder.js");handler.do_GET()
        self.assertEqual(handler.results[0][0],200)
        self.assertIn(b"CCAProtocol",handler.results[0][1])
        denied=self.handler(peer="10.0.0.8",path="/cca-decoder.js");denied.do_GET()
        self.assertEqual(denied.results[0][0],403)

    def test_handler_upload_body_cap_and_binary_forward(self):
        binary=b"fw\x00\xff"
        h=self.handler(path="/api/endpoint/update")
        h.headers["Content-Type"]="application/octet-stream";h.headers["Content-Length"]=str(len(binary));h.rfile=io.BytesIO(binary)
        h.do_POST()
        self.assertEqual(h.results[0][0],202)
        self.assertEqual(self.gateway.calls[-1][2],binary)
        too_big=self.handler(path="/api/endpoint/update")
        too_big.headers["Content-Type"]="application/octet-stream";too_big.headers["Content-Length"]=str(app.MAX_FIRMWARE+1)
        too_big.do_POST()
        self.assertEqual(too_big.results[0][0],413)
        wrong_type=self.handler(path="/api/endpoint/update")
        wrong_type.headers["Content-Type"]="text/plain";wrong_type.headers["Content-Length"]="1"
        wrong_type.do_POST()
        self.assertEqual(wrong_type.results[0][0],415)

    def test_zigbee_node_update_and_enroll(self):
        self.assertEqual(app.MAX_ZIGBEE_FIRMWARE,0x180000)
        image=b"\xe9signed\x00node"
        h=self.handler(path="/api/zigbee/update")
        h.headers["Content-Type"]="application/octet-stream";h.headers["Content-Length"]=str(len(image));h.rfile=io.BytesIO(image)
        h.do_POST()
        self.assertEqual(h.results[0][0],202)
        self.assertEqual(self.gateway.calls[-1],("POST","/api/zigbee/update",image,"application/octet-stream"))
        # The node image may exceed the endpoint's limit, but not its own.
        big=self.handler(path="/api/zigbee/update")
        big.headers["Content-Type"]="application/octet-stream";big.headers["Content-Length"]=str(app.MAX_FIRMWARE+1)
        big.rfile=io.BytesIO(b"x"*(app.MAX_FIRMWARE+1))
        big.do_POST(); self.assertEqual(big.results[0][0],202)
        over=self.handler(path="/api/zigbee/update")
        over.headers["Content-Type"]="application/octet-stream";over.headers["Content-Length"]=str(app.MAX_ZIGBEE_FIRMWARE+1)
        over.do_POST(); self.assertEqual(over.results[0][0],413)
        endpoint=self.handler(path="/api/endpoint/update")
        endpoint.headers["Content-Type"]="application/octet-stream";endpoint.headers["Content-Length"]=str(app.MAX_FIRMWARE+1)
        endpoint.do_POST(); self.assertEqual(endpoint.results[0][0],413)
        # Enrollment takes exactly an empty JSON object.
        e=self.handler(path="/api/zigbee/enroll")
        e.headers["Content-Type"]="application/json";e.headers["Content-Length"]="2";e.rfile=io.BytesIO(b"{}")
        e.do_POST()
        self.assertEqual(e.results[0][0],200)
        self.assertEqual(self.gateway.calls[-1],("POST","/api/zigbee/enroll",b"{}","application/json"))
        for body in (b'{"x":1}',b'[]'):
            bad=self.handler(path="/api/zigbee/enroll")
            bad.headers["Content-Type"]="application/json";bad.headers["Content-Length"]=str(len(body));bad.rfile=io.BytesIO(body)
            bad.do_POST(); self.assertEqual(bad.results[0][0],400)

    @staticmethod
    def sidecar_status(**changes):
        status={"schema_version":1,"supported":True,"online":True,"mac":"10:bd:a3:b1:5b:f0","boot_id":7,"slot":0,
                "version":"test","elf_sha256":"a"*64,"antenna":"external","pending_verify":False,"confirmed":True,
                "image_limit":app.MAX_SIDECAR_FIRMWARE,"update":{"state":"idle","busy":False,"offset":0,"total":0,
                "error":"","retry_allowed":True,"expected_elf_sha256":""}}
        status.update(changes)
        return status

    def test_sidecar_proxy_limit_cache_and_old_gateway(self):
        data=self.sidecar_status();original=self.gateway.request
        def request(path, method="GET", body=None, content_type=None):
            if path=="/api/sidecar/status":
                self.gateway.calls.append((method,path,body,content_type))
                return 200,"application/json",json.dumps(data).encode()
            if path=="/api/sidecar/update":
                self.gateway.calls.append((method,path,body,content_type))
                return 202,"application/json",b'{"state":"reconciling"}'
            return original(path,method,body,content_type)
        self.gateway.request=request;self.panel.sidecar.poll_once()
        before=len(self.gateway.calls)
        for _ in range(3):
            h=self.handler(path="/api/sidecar/status");h.do_GET()
            self.assertEqual(json.loads(h.results[0][1])["mac"],"10:bd:a3:b1:5b:f0")
        self.assertEqual(len(self.gateway.calls),before)  # browser tabs only read the shared cache
        image=b"\xe9"+b"x"*(app.MAX_SIDECAR_FIRMWARE-1)
        h=self.handler(path="/api/sidecar/update")
        h.headers["Content-Type"]="application/octet-stream";h.headers["Content-Length"]=str(len(image));h.rfile=io.BytesIO(image)
        h.do_POST();self.assertEqual(h.results[0][0],202)
        self.assertEqual(self.gateway.calls[-1],("POST","/api/sidecar/update",image,"application/octet-stream"))
        self.assertTrue(json.loads(self.panel.proxy("sidecar_status")[2])["monitoring"]["awaiting_fresh_status"])
        self.assertEqual(self.panel.proxy("sidecar_update",body=image)[0],409)
        self.panel.sidecar.poll_once()
        self.assertFalse(json.loads(self.panel.proxy("sidecar_status")[2])["monitoring"]["awaiting_fresh_status"])
        for size,ctype,expected in ((app.MAX_SIDECAR_FIRMWARE+1,"application/octet-stream",413),(1,"text/plain",415)):
            h=self.handler(path="/api/sidecar/update");h.headers["Content-Type"]=ctype;h.headers["Content-Length"]=str(size)
            h.do_POST();self.assertEqual(h.results[0][0],expected)
        before=len(self.gateway.calls)
        self.panel.sidecar.feed=SimpleNamespace(pause=lambda:self.fail("invalid image paused the feed"))
        for body in (b"\xe9"*8191,b"\xe9"*8193,b"x"*8192):
            h=self.handler(path="/api/sidecar/update");h.headers["Content-Type"]="application/octet-stream"
            h.headers["Content-Length"]=str(len(body));h.rfile=io.BytesIO(body);h.do_POST()
            self.assertEqual(h.results[0][0],400)
        self.assertEqual(len(self.gateway.calls),before)  # invalid images never reach the upload or pause the feed
        self.panel.sidecar.feed=None
        blocked=self.handler(path="/api/sidecar/status?arbitrary=1");blocked.do_GET();self.assertEqual(blocked.results[0][0],404)
        self.gateway.request=lambda *a,**k:(404,"application/json",b'{}')
        self.panel.sidecar.poll_once()
        self.assertFalse(json.loads(self.panel.proxy("sidecar_status")[2])["supported"])
        self.assertEqual(self.panel.proxy("sidecar_update",body=image)[0],409)

    def test_sidecar_upload_is_independent_and_uncertain_result_needs_new_status(self):
        started,release=threading.Event(),threading.Event();original=self.gateway.request
        status_started,status_release=threading.Event(),threading.Event();hold_status=[False]
        data=self.sidecar_status()
        def request(path, method="GET", body=None, content_type=None):
            if path=="/api/sidecar/status":
                self.gateway.calls.append((method,path,body,content_type))
                if hold_status[0]:status_started.set();status_release.wait(5)
                return 200,"application/json",json.dumps(data).encode()
            if path=="/api/sidecar/update":
                self.gateway.calls.append((method,path,body,content_type));started.set();release.wait(5);raise OSError("response lost")
            return original(path,method,body,content_type)
        self.gateway.request=request;self.panel.sidecar.poll_once();self.collect()
        errors=[]
        def upload():
            try:self.panel.proxy("sidecar_update",body=b"\xe9signed")
            except OSError as exc:errors.append(str(exc))
        t=threading.Thread(target=upload);t.start()
        try:
            self.assertTrue(started.wait(2));self.assertTrue(json.loads(self.panel.proxy("sidecar_status")[2])["monitoring"]["upload_in_flight"])
            self.collect()  # ordinary monitoring remains live during the upload
            self.panel.sidecar.poll_once()
            self.assertEqual(self.panel.proxy("sidecar_update",body=b"\xe9signed")[0],409)
            self.assertTrue(self.gateway.calls[-1][1].startswith("/api/sidecar/status"))
            hold_status[0]=True
            poll=threading.Thread(target=self.panel.sidecar.poll_once);poll.start();self.assertTrue(status_started.wait(2))
        finally:
            release.set();t.join(2)
            status_release.set()
            if 'poll' in locals():poll.join(2)
        self.assertEqual(errors,["response lost"])
        self.assertEqual(sum(c[1]=="/api/sidecar/update" for c in self.gateway.calls),1)
        self.assertFalse(any(c[1]=="/api/maintenance" for c in self.gateway.calls))
        self.assertTrue(json.loads(self.panel.proxy("sidecar_status")[2])["monitoring"]["awaiting_fresh_status"])
        self.assertEqual(self.panel.proxy("sidecar_update",body=b"\xe9signed")[0],409)
        data["update"]={**data["update"],"state":"uncertain","retry_allowed":False}
        hold_status[0]=False
        self.panel.sidecar.poll_once()
        self.assertEqual(self.panel.proxy("sidecar_update",body=b"\xe9signed")[0],409)

    def test_sidecar_requires_identity_antenna_and_gateway_permission(self):
        data=self.sidecar_status()
        self.gateway.request=lambda *a,**k:(200,"application/json",json.dumps(data).encode())
        for change in ({"mac":"10:bd:a3:b1:5b"},{"mac":"10:BD:A3:B1:5B:F0"},{"mac":"00:00:00:00:00:00"},{"mac":"01:00:5e:00:00:01"},{"mac":None},{"antenna":"onboard"},{"online":False},{"pending_verify":True},
                       {"update":{"busy":True,"retry_allowed":True}},{"update":{"busy":False,"retry_allowed":False}}):
            data.clear();data.update(self.sidecar_status(**change));self.panel.sidecar.poll_once()
            self.assertEqual(self.panel.proxy("sidecar_update",body=b"\xe9signed")[0],409,change)

    def test_sidecar_accepts_any_well_formed_unicast_mac(self):
        data=self.sidecar_status(mac="10:bd:a3:cd:09:54")
        self.gateway.request=lambda *a,**k:(200,"application/json",json.dumps(data).encode())
        self.panel.sidecar.poll_once()
        with self.panel.sidecar.lock:
            self.assertTrue(self.panel.sidecar._ready())

    def test_sidecar_status_yields_to_collector_without_queueing(self):
        code,_,raw=self.panel.proxy("sidecar_status")
        self.assertEqual(code,503)
        self.assertEqual(json.loads(raw),{"error":"Waiting for sidecar status","reason":"not yet polled","last_error":None})
        self.panel.upstream.acquire()
        try:
            self.assertIsNone(self.panel.sidecar.poll_once())
            self.assertIsNone(self.panel.sidecar.poll_once())
            self.assertEqual(self.gateway.calls,[])
            waiting=json.loads(self.panel.proxy("sidecar_status")[2])
            self.assertEqual(waiting["reason"],"gateway collector busy")
        finally:
            self.panel.upstream.release()
        self.gateway.fail=True
        self.assertFalse(self.panel.sidecar.poll_once())
        waiting=json.loads(self.panel.proxy("sidecar_status")[2])
        self.assertEqual((waiting["reason"],waiting["last_error"]),("request failed","offline"))
        self.gateway.fail=False
        self.assertTrue(self.panel.sidecar.poll_once())
        self.assertEqual(self.panel.proxy("sidecar_status")[0],200)
        self.assertEqual(self.gateway.calls[-1][1],"/api/sidecar/status")

    def test_sidecar_status_reports_request_in_progress(self):
        started,release=threading.Event(),threading.Event()
        def request(*args,**kwargs):
            started.set();release.wait(2)
            return 200,"application/json",json.dumps(self.sidecar_status()).encode()
        self.gateway.request=request
        worker=threading.Thread(target=self.panel.sidecar.poll_once);worker.start()
        try:
            self.assertTrue(started.wait(1))
            waiting=json.loads(self.panel.proxy("sidecar_status")[2])
            self.assertEqual(waiting["reason"],"request in progress")
            self.assertIsNone(self.panel.sidecar.poll_once())
            waiting=json.loads(self.panel.proxy("sidecar_status")[2])
            self.assertEqual(waiting["reason"],"another sidecar poll in progress")
        finally:
            release.set();worker.join(2)
        self.assertEqual(self.panel.proxy("sidecar_status")[0],200)

    def test_sidecar_background_waits_for_collector_then_populates_cache(self):
        class ObservedLock:
            def __init__(self): self.lock=threading.Lock();self.waiting=threading.Event()
            def acquire(self,blocking=True):
                if blocking: self.waiting.set()
                return self.lock.acquire(blocking=blocking)
            def release(self): self.lock.release()
        upstream=ObservedLock();upstream.acquire(blocking=False)
        self.panel.upstream=self.panel.sidecar.upstream=upstream
        requested=threading.Event()
        def request(path,*args,**kwargs):
            self.gateway.calls.append(path);requested.set()
            return 200,"application/json",json.dumps(self.sidecar_status()).encode()
        self.gateway.request=request
        worker=threading.Thread(target=self.panel.sidecar.run);worker.start()
        held=True
        try:
            self.assertTrue(upstream.waiting.wait(1))
            self.assertEqual(self.gateway.calls,[])
            self.assertEqual(json.loads(self.panel.proxy("sidecar_status")[2])["reason"],"waiting for gateway collector")
            self.assertIsNone(self.panel.sidecar.poll_once())  # a preflight poll never queues
            upstream.release();held=False
            self.assertTrue(requested.wait(1))
        finally:
            if held: upstream.release()
            self.panel.stop.set();self.panel.sidecar.wake.set();worker.join(2)
        self.assertFalse(worker.is_alive())
        code,_,raw=self.panel.proxy("sidecar_status")
        self.assertEqual(code,200)
        self.assertEqual(json.loads(raw)["mac"],"10:bd:a3:b1:5b:f0")

    def test_sidecar_never_uploads_if_feed_has_not_stopped(self):
        data=self.sidecar_status();starts=[]
        def request(path,method="GET",body=None,content_type=None):
            self.gateway.calls.append((method,path,body,content_type))
            return 200,"application/json",json.dumps(data).encode()
        self.gateway.request=request
        self.panel.sidecar.feed=SimpleNamespace(pause=lambda:False,start=lambda:starts.append(True) or True)
        self.panel.sidecar.poll_once()
        code,_,raw=self.panel.proxy("sidecar_update",body=b"\xe9"*8192)
        self.assertEqual(code,503);self.assertIn("no image was sent",json.loads(raw)["error"])
        self.assertFalse(any(c[1]=="/api/sidecar/update" for c in self.gateway.calls))
        self.assertTrue(json.loads(self.panel.proxy("sidecar_status")[2])["monitoring"]["event_feed_paused"])
        self.panel.sidecar.poll_once();self.panel.sidecar.poll_once()
        self.assertEqual(starts,[True])

    def test_handler_transactional_config_put(self):
        doc={"generation":4,"hash":"abc123","zones":[{"zone_id":1,"name":"Kitchen","n4_group":"uuid","serial":"123","warm_dim_curve":1}]}
        body=json.dumps(doc).encode()
        h=self.handler("172.30.32.2","/api/config")
        h.command="PUT";h.headers["Content-Type"]="application/json";h.headers["Content-Length"]=str(len(body));h.rfile=io.BytesIO(body)
        h.do_PUT()
        self.assertEqual(h.results[0][0],200)
        method,path,forwarded,ctype=self.gateway.calls[-1]
        self.assertEqual((method,path,ctype),("PUT","/api/config","application/json"))
        self.assertEqual(json.loads(forwarded),doc)

    def test_timezone_proxy_validates_auth_and_writes(self):
        self.collect()
        with self.panel.lock: self.panel.cache["timezone"] = ({"timezone":"UTC0"}, 1)
        h=self.handler(path="/api/timezone");h.do_GET()
        self.assertEqual(json.loads(h.results[0][1])["timezone"],"UTC0")
        for zone, peer, expected in [("America/Los_Angeles","172.30.32.2",200),("No/Such_Zone","172.30.32.2",400),("America/Los_Angeles","10.0.0.8",403)]:
            body=json.dumps({"timezone":zone}).encode();h=self.handler(peer,path="/api/timezone")
            h.headers["Content-Type"]="application/json";h.headers["Content-Length"]=str(len(body));h.rfile=io.BytesIO(body);h.do_PUT()
            self.assertEqual(h.results[0][0],expected)
        self.assertEqual([c[1] for c in self.gateway.calls].count("/api/timezone"),1)
        self.assertEqual(self.panel.timezone_due,0)
        self.assertEqual(json.loads(self.panel.proxy("timezone")[2])["timezone"],"UTC0")

    def test_timezone_collector_gracefully_handles_old_gateway_and_retry(self):
        self.collect()
        original=self.gateway.request
        def respond(path, *args):
            if path == "/api/timezone": return 404,"application/json",b'{}'
            return original(path,*args)
        self.gateway.request=respond;self.panel.next_poll=0;self.panel.timezone_due=0;self.panel.config_due=float("inf");self.panel.ketra_due=float("inf")
        self.panel.archive_poll_once()
        self.assertTrue(json.loads(self.panel.proxy("timezone")[2])["unsupported"])
        self.assertTrue(self.panel.online)
        self.assertGreater(self.panel.timezone_due,app.time.monotonic())
        self.panel.next_poll=0;self.panel.archive_poll_once()
        self.assertTrue(self.gateway.calls[-1][1].startswith("/api/snapshot"))

    def test_ketra_inventory_is_collected_proxied_and_written_through(self):
        self.collect()
        inventory={"generation":3,"hash":77,"source":{"pan":0,"logical":17,"interface":0,"channel":0,"subchannel":0},
                   "zones":[],"lamps_live":[]}
        original=self.gateway.request
        def respond(path, *args):
            if path == "/api/ketra":
                self.gateway.calls.append((args[0] if args else "GET",path))
                return 200,"application/json",json.dumps(inventory).encode()
            return original(path,*args)
        self.gateway.request=respond;self.panel.next_poll=0;self.panel.ketra_due=0
        self.panel.config_due=self.panel.timezone_due=float("inf")
        self.panel.archive_poll_once()
        self.assertEqual(self.gateway.calls[-1][1],"/api/ketra")
        self.assertGreater(self.panel.ketra_due,app.time.monotonic())
        h=self.handler(path="/api/ketra");h.do_GET()
        self.assertEqual(json.loads(h.results[0][1])["generation"],3)
        good={"generation":3,"hash":77,"source":None,"zones":[]}
        for body, expected in [(good,200),({"generation":3,"hash":77,"zones":[]},400),
                               (dict(good,source=5),400),(dict(good,extra=1),400)]:
            raw=json.dumps(body).encode();h=self.handler(path="/api/ketra")
            h.headers["Content-Type"]="application/json";h.headers["Content-Length"]=str(len(raw));h.rfile=io.BytesIO(raw);h.do_PUT()
            self.assertEqual(h.results[0][0],expected)
        self.assertEqual([c[1] for c in self.gateway.calls].count("/api/ketra"),2)  # one collect, one write
        self.assertEqual(self.panel.ketra_due,0)  # re-read after a write
        # Old gateways: marked unsupported, retried after five minutes, monitoring unaffected.
        def old(path, *args):
            if path == "/api/ketra": return 404,"application/json",b'{}'
            return original(path,*args)
        self.gateway.request=old;self.panel.next_poll=0;self.panel.ketra_due=0
        self.panel.archive_poll_once()
        self.assertTrue(json.loads(self.panel.proxy("ketra")[2])["unsupported"])
        self.assertTrue(self.panel.online)
        self.assertGreater(self.panel.ketra_due,app.time.monotonic()+200)

    def test_gateway_adds_computed_firmware_digest_and_long_timeout(self):
        binary=b"abc\x00"
        captured={}
        class Response:
            status=202
            def read(self,n): return b'{"status":"rebooting"}'
            def getheader(self,*args): return "application/json"
        class Connection:
            def __init__(self,host,port,timeout): captured["timeout"]=timeout
            def request(self,method,path,body,headers): captured.update(method=method,path=path,body=body,headers=headers)
            def getresponse(self): return Response()
            def close(self): pass
        with patch("app.http.client.HTTPConnection",Connection):
            client=app.Gateway("http://localhost","token")
            self.assertEqual(client.request("/api/endpoint/update","POST",binary,"application/octet-stream")[0],202)
        import hashlib
        self.assertEqual(captured["headers"]["X-SHA256"],hashlib.sha256(binary).hexdigest())
        self.assertEqual(captured["timeout"],300)
        with patch("app.http.client.HTTPConnection",Connection):
            client=app.Gateway("http://localhost","token")
            self.assertEqual(client.request("/api/zigbee/update","POST",binary,"application/octet-stream")[0],202)
        self.assertEqual(captured["headers"]["X-SHA256"],hashlib.sha256(binary).hexdigest())
        self.assertEqual(captured["timeout"],600)
        with patch("app.http.client.HTTPConnection",Connection):
            self.assertEqual(client.request("/api/sidecar/update","POST",binary,"application/octet-stream")[0],202)
        self.assertEqual(captured["headers"]["X-SHA256"],hashlib.sha256(binary).hexdigest())
        self.assertEqual(captured["timeout"],600)
        with patch("app.http.client.HTTPConnection",Connection):
            self.assertEqual(client.request("/api/cca/node-update","POST",binary,"application/octet-stream")[0],202)
        self.assertEqual(captured["headers"]["X-SHA256"],hashlib.sha256(binary).hexdigest())
        self.assertEqual(captured["timeout"],60)

    def test_reconnect_after_gateway_disconnect(self):
        self.collect()
        self.gateway.fail=True
        self.collect()
        self.assertFalse(self.panel.online)
        self.assertTrue(json.loads(self.panel.proxy("status")[2])["monitoring"]["delayed"])
        self.gateway.fail=False
        self.collect()
        self.assertTrue(self.panel.online)
        self.assertIsNone(self.panel.last_error)

    def test_firmware_reboot_status_and_endpoint_reconnect(self):
        self.collect()
        self.assertTrue(json.loads(self.panel.proxy("status")[2])["endpoint_online"])
        code,_,raw=self.panel.proxy("update",body=b"firmware",content_type="application/octet-stream")
        self.assertEqual(code,202)
        self.assertEqual(json.loads(raw)["status"],"rebooting")
        self.collect()
        self.assertFalse(json.loads(self.panel.proxy("status")[2])["endpoint_online"])
        self.gateway.endpoint_online=True;self.collect()
        self.assertTrue(json.loads(self.panel.proxy("status")[2])["endpoint_online"])

    def test_ten_browsers_never_add_upstream_requests(self):
        from concurrent.futures import ThreadPoolExecutor
        self.collect();calls=len(self.gateway.calls)
        def browse(_):
            for _ in range(20):
                for route in ("status","devices","events"):
                    self.assertEqual(self.panel.proxy(route)[0],200)
        with ThreadPoolExecutor(max_workers=10) as pool:list(pool.map(browse,range(10)))
        self.assertEqual(len(self.gateway.calls),calls)

    def test_backoff_and_retry_after_cannot_be_bypassed_by_browser(self):
        self.gateway.fail=True;self.gateway.retry_after=0
        for n,delay in enumerate((2,4,8,16,30,30),1):
            with patch("app.time.monotonic",return_value=100):
                self.panel.next_poll=0;self.panel.archive_poll_once()
                self.assertEqual(self.panel.next_poll,100+delay)
                calls=len(self.gateway.calls)
                self.panel.archive_poll_once()
                self.panel.proxy("status");self.panel.proxy("events")
                self.assertEqual(len(self.gateway.calls),calls)
        self.gateway.retry_after=60
        with patch("app.time.monotonic",return_value=200):
            self.panel.next_poll=0;self.panel.archive_poll_once()
            self.assertEqual(self.panel.next_poll,260)

    def test_program_cache_busy_and_explicit_refresh(self):
        query=[("zone","0"),("page","0")]
        self.assertEqual(self.panel.proxy("program",query)[0],200)
        calls=len(self.gateway.calls)
        self.panel.proxy("program",query)
        self.assertEqual(len(self.gateway.calls),calls)
        self.panel.proxy("program",query+[("refresh","1")])
        self.assertEqual(len(self.gateway.calls),calls+1)
        with self.panel.upstream:
            self.assertEqual(self.panel.proxy("program",[("zone","1")])[0],503)
            self.assertIsNone(self.panel.archive_poll_once())
        self.assertEqual(len(self.gateway.calls),calls+1)

    def test_legacy_collector_is_serial_and_browser_reads_are_cached(self):
        class Legacy(StubGateway):
            def request(self,path,*args):
                if path.startswith("/api/snapshot"):
                    self.calls.append(("GET",path,None,None));return 404,"application/json",b'{}'
                return super().request(path,*args)
        self.panel.gateway=Legacy()
        self.collect();self.assertFalse(self.panel.snapshot_supported)
        self.collect();self.collect()
        calls=len(self.panel.gateway.calls)
        self.panel.proxy("status");self.panel.proxy("devices")
        self.assertEqual(len(self.panel.gateway.calls),calls)

    def test_gaps_inside_cached_event_history_are_reported(self):
        with self.panel.lock:
            self.panel._events({"boot_id":1,"events":[{"id":1},{"id":5}]})
        data=json.loads(self.panel.proxy("events",[("after","1"),("boot_id","1")])[2])
        self.assertEqual(data["lost"],3)
        self.assertEqual([e["id"] for e in data["events"]],[5])

    def test_optional_config_failure_does_not_starve_snapshots(self):
        self.collect()
        class DeferredConfig(StubGateway):
            retry_after=2
            def request(self,path,*args):
                if path=="/api/config":return 503,"application/json",b'{}'
                return super().request(path,*args)
        self.panel.gateway=DeferredConfig()
        self.panel.next_poll=self.panel.config_due=0
        self.panel.archive_poll_once()
        self.assertGreater(self.panel.config_due,0)
        self.assertTrue(self.panel.online)
        self.panel.next_poll=0
        self.panel.archive_poll_once()
        self.assertTrue(self.panel.gateway.calls[-1][1].startswith("/api/snapshot"))

    def test_legacy_gateway_upgrade_is_detected_without_app_restart(self):
        self.panel.snapshot_supported=False
        self.panel.snapshot_retry_at=50
        with patch("app.time.monotonic",return_value=100):
            self.collect()
        self.assertTrue(self.panel.snapshot_supported)
        self.assertTrue(self.gateway.calls[-1][1].startswith("/api/snapshot"))

    def test_inflight_collection_does_not_queue_browser_operations(self):
        import threading
        self.collect()
        entered=threading.Event();release=threading.Event()
        class SlowGateway(StubGateway):
            def request(self,*args):
                entered.set();release.wait(3)
                return super().request(*args)
        self.panel.gateway=SlowGateway();self.panel.next_poll=0
        worker=threading.Thread(target=self.panel.archive_poll_once)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            for _ in range(10):
                self.assertEqual(self.panel.proxy("status")[0],200)
                self.assertEqual(self.panel.proxy("program")[0],503)
                self.assertIsNone(self.panel.archive_poll_once())
            self.assertEqual(len(self.panel.gateway.calls),0)
        finally:release.set();worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(self.panel.gateway.calls),1)

    def test_maintenance_is_explicit_and_can_end_during_monitoring_backoff(self):
        bad=self.handler(path="/api/maintenance")
        bad.headers["Content-Length"]="16";bad.rfile=io.BytesIO(b'{"enabled":"no"}')
        bad.do_POST();self.assertEqual(bad.results[0][0],400)
        self.panel.last_error="offline";self.panel.next_poll=float("inf")
        self.assertEqual(self.panel.proxy("maintenance",body=b'{"enabled":false}',content_type="application/json")[0],200)
        self.assertEqual(self.gateway.calls[-1][0:2],("POST","/api/maintenance"))

    def json_request(self, method, path, value, peer="172.30.32.2", content_type="application/json"):
        body=value if isinstance(value,bytes) else json.dumps(value).encode()
        h=self.handler(peer,path)
        h.headers["Content-Type"]=content_type;h.headers["Content-Length"]=str(len(body));h.rfile=io.BytesIO(body)
        getattr(h,"do_"+method)()
        return h.results[0]

    def test_endpoint_power_choice_is_exact_and_bypasses_monitoring_backoff(self):
        for value, peer, ctype, expected in [({"enabled":"no"},"172.30.32.2","application/json",400),
                                             ({"enabled":False,"extra":1},"172.30.32.2","application/json",400),
                                             ({"enabled":1},"172.30.32.2","application/json",400),
                                             ({"enabled":False},"172.30.32.2","text/plain",400),
                                             ({"enabled":False},"10.0.0.8","application/json",403)]:
            self.assertEqual(self.json_request("PUT","/api/endpoint/power",value,peer,ctype)[0],expected)
        self.assertEqual(self.gateway.calls,[])
        self.panel.last_error="offline";self.panel.next_poll=float("inf")
        self.assertEqual(self.json_request("PUT","/api/endpoint/power",{"enabled":False})[0],200)
        method,path,forwarded,ctype=self.gateway.calls[-1]
        self.assertEqual((method,path,json.loads(forwarded),ctype),("PUT","/api/endpoint/power",{"enabled":False},"application/json"))
        self.assertEqual(self.panel.next_poll,0)

    def test_disabled_zone_list_is_exact_and_forwarded(self):
        for value in ({"zone_ids":"31467"},{"zone_ids":[31467,31467]},{"zone_ids":[70000]},{"zone_ids":[True]},
                      {"zone_ids":[1],"extra":1},[31467],{"zone_ids":[1.0]}):
            self.assertEqual(self.json_request("PUT","/api/zones/disabled",value)[0],400)
        self.assertEqual(self.gateway.calls,[])
        self.assertEqual(self.json_request("PUT","/api/zones/disabled",{"zone_ids":[31467]})[0],200)
        method,path,forwarded,ctype=self.gateway.calls[-1]
        self.assertEqual((method,path,json.loads(forwarded),ctype),("PUT","/api/zones/disabled",{"zone_ids":[31467]},"application/json"))

    def test_safety_clear_requires_the_exact_confirmation(self):
        for value in [{},{"confirm":"yes"},{"confirm":"clear-r1-latch","force":True},b"clear-r1-latch"]:
            self.assertEqual(self.json_request("POST","/api/endpoint/safety/clear",value)[0],400)
        self.assertEqual(self.json_request("POST","/api/endpoint/safety/clear",{"confirm":"clear-r1-latch"},"10.0.0.8")[0],403)
        self.assertEqual(self.gateway.calls,[])
        self.panel.last_error="offline";self.panel.next_poll=float("inf")
        self.json_request("POST","/api/endpoint/safety/clear",{"confirm":"clear-r1-latch"})
        method,path,forwarded,_=self.gateway.calls[-1]
        self.assertEqual((method,path,json.loads(forwarded)),("POST","/api/endpoint/safety/clear",{"confirm":"clear-r1-latch"}))

    def test_gateway_response_size_limit(self):
        class Response:
            status=200
            def read(self,n): return b"x"*(app.MAX_RESPONSE+1)
            def getheader(self,*args): return "application/json"
        class Connection:
            def __init__(self,*args,**kwargs): pass
            def request(self,*args,**kwargs): pass
            def getresponse(self): return Response()
            def close(self): pass
        with patch("app.http.client.HTTPConnection",Connection):
            client=app.Gateway("http://localhost","token")
            with self.assertRaises(ValueError): client.request("/api/status")

    def test_home_assistant_snapshot_normalises_and_caches(self):
        snap=self.ha.snapshot()
        self.assertTrue(snap["available"])
        self.assertEqual(snap["time_zone"],"Europe/London")
        self.assertEqual(snap["sun"],{"next_rising":"2026-10-26T06:52:00+00:00","next_setting":None})
        self.assertEqual([l["entity_id"] for l in snap["lights"]],["light.kitchen","light.bad"])
        self.assertEqual(snap["lights"][0]["serial"],"12345678")
        self.assertEqual((snap["lights"][0]["zone_id"],snap["lights"][1]["zone_id"]),("1379",None))
        self.assertEqual((snap["lights"][1]["brightness"],snap["lights"][1]["color_temp_kelvin"],snap["lights"][1]["serial"]),(None,None,None))
        method,path,body=self.ha.calls[-1]
        self.assertEqual((method,path),("POST","/template"))
        self.assertEqual(body["variables"],{"integrations":["lutron_caseta"]})
        self.assertEqual(body["template"],app.HA_TEMPLATE)
        calls=len(self.ha.calls);self.ha.snapshot();self.assertEqual(len(self.ha.calls),calls)

    def test_home_assistant_unavailable_without_token_or_on_error(self):
        self.assertFalse(app.HomeAssistant("",["lutron"]).snapshot()["available"])
        self.ha.fail=True
        snap=self.ha.snapshot()
        self.assertFalse(snap["available"])
        self.assertNotIn("supervisor-token",json.dumps(snap))

    def test_handler_home_assistant_route_is_fixed(self):
        h=self.handler(path="/api/ha");h.do_GET()
        self.assertEqual(h.results[0][0],200)
        self.assertTrue(h.results[0][1]["available"])
        for path in ("/api/ha?template=x","/api/ha/states"):
            blocked=self.handler(path=path);blocked.do_GET()
            self.assertEqual(blocked.results[0][0],404)
        denied=self.handler(peer="10.0.0.8",path="/api/ha");denied.do_GET()
        self.assertEqual(denied.results[0][0],403)


# Show 31779 as transferred to the Office A20: minute, 16-bit level, Kelvin, vibrancy.
SHOW_31779=[{"minute":m,"level":l,"cct":c,"field2":v} for m,l,c,v in
            ((240,19123,1800,25),(377,25717,2130,25),(600,65279,4000,35),(1020,65279,4000,35),(1206,25717,2130,25),(1320,19123,1800,25))]


def at(hour,minute=0): return (hour*60+minute)*60000


class FakeMqtt:
    def __init__(self): self.messages=[];self.closed=False;self.fail=False
    def publish(self,topic,payload,retain=False):
        if self.fail: raise ConnectionError("broker gone")
        self.messages.append((topic,payload.decode() if isinstance(payload,bytes) else payload,retain))
    def service(self):
        if self.fail: raise ConnectionError("broker closed the connection")
    def close(self): self.closed=True
    def topics(self,suffix): return [m for m in self.messages if m[0].endswith(suffix)]


class ShowSensorTests(unittest.TestCase):
    def test_show_evaluation_matches_endpoint_arithmetic(self):
        self.assertEqual([app.level16_to_x100(v) for v in (0,1,32640,65279,65535)],[0,100,5050,10000,10000])
        knot=app.show_state(SHOW_31779,at(4))
        self.assertEqual(knot,{"level_x100":app.level16_to_x100(19123),"cct":1800,"vibrancy":25})
        # 19:35 is 155 of the 186 minutes from 17:00 (4000 K) to 20:06 (2130 K): 2441.67 K rounds to 2442.
        evening=app.show_state(SHOW_31779,at(19,35))
        self.assertEqual((evening["cct"],evening["vibrancy"]),(2442,27))
        self.assertEqual(app.show_state(SHOW_31779,at(2))["cct"],1800)  # overnight segment wraps 22:00 → 04:00
        wrap=[{"minute":60,"level":0,"cct":2000,"field2":None},{"minute":1380,"level":65279,"cct":4000,"field2":None}]
        midnight=app.show_state(wrap,0)
        self.assertEqual((midnight["cct"],midnight["level_x100"],midnight["vibrancy"]),(3000,5050,None))
        self.assertEqual(app.show_state(wrap[:1],at(12))["cct"],2000)
        self.assertIsNone(app.show_state([],0));self.assertIsNone(app.show_state(SHOW_31779,app.DAY_MS))

    def test_programming_snapshot_validation(self):
        data={"selected":True,"show":31779,"programmed":True,"brightness_override_x100":2500,
              "shows":[{"id":31779,"knots":SHOW_31779},{"id":5,"knots":[{"minute":1440,"level":0,"cct":0,"field2":None}]},
                       {"id":"6","knots":SHOW_31779},"junk"]}
        program=app.show_program(data)
        self.assertEqual(sorted(program["shows"]),[31779])
        self.assertEqual((program["selected"],program["show"],program["override_x100"]),(True,31779,2500))
        self.assertIsNone(app.show_program({"selected":"yes"}))
        self.assertIsNone(app.show_program([]))
        self.assertIsNone(app.show_program(dict(data,brightness_override_x100=10001))["override_x100"])

    def test_zone_state_separates_target_requested_and_confirmed(self):
        program=app.show_program({"selected":True,"show":31779,"programmed":True,"brightness_override_x100":None,
                                  "shows":[{"id":31779,"knots":SHOW_31779}]})
        zone={"zone":0,"zone_id":30861,"serial":90130861,"name":"office",
              "requested":{"flags":0x0b,"level_x100":4950,"cct":2442,"x":4600,"y":4100,"vibrancy":27,"seq":9},
              "confirmed":{"level_x100":4949,"source":"observed","seq":9,"at_ms":5}}
        state=app.zone_show_state(zone,program,10,at(19,35))
        self.assertEqual((state["active_show"],state["target_cct"],state["requested_cct"]),("31779",2442,2442))
        self.assertEqual((state["requested_brightness"],state["confirmed_brightness"]),(49.5,49.49))
        self.assertEqual(state["target_brightness"],app.level16_to_x100(app._interpolate(65279,25717,at(2,35),at(3,6)))/100)
        self.assertEqual(state["attributes"]["target_vibrancy"],27)
        self.assertIsNone(state["attributes"]["requested_xy"])  # XY flag not set
        override=dict(program,override_x100=10000)
        self.assertEqual(app.zone_show_state(zone,override,10,at(19,35))["target_brightness"],100.0)
        off=dict(zone,requested={"flags":0x01,"level_x100":0,"cct":2442})
        self.assertEqual((app.zone_show_state(off,program,10,at(19,35))["requested_cct"],
                          app.zone_show_state(off,program,10,at(19,35))["requested_brightness"]),(None,0.0))
        xy=dict(zone,requested={"flags":0x05,"level_x100":5000,"x":5137,"y":4164})
        self.assertEqual(app.zone_show_state(xy,program,10,at(12))["attributes"]["requested_xy"],[0.5137,0.4164])
        self.assertEqual(app.zone_show_state(zone,dict(program,selected=False),10,at(12))["active_show"],"not_selected")
        stale=app.zone_show_state(zone,program,app.PROGRAM_STALE_S+1,at(12))
        self.assertEqual((stale["active_show"],stale["target_cct"],stale["requested_cct"]),(None,None,2442))
        self.assertIsNone(app.zone_show_state({"zone":0},None,None,at(12))["active_show"])

    def test_mqtt_packets_and_connect_handshake(self):
        import socket,threading
        self.assertEqual(app._mqtt_packet(0x30,b"x"*321)[:3],b"\x30\xc1\x02")
        listener=socket.socket();listener.bind(("127.0.0.1",0));listener.listen(1)
        received=[]
        def broker(code):
            conn,_=listener.accept()
            received.append(conn.recv(4096));conn.sendall(bytes([0x20,2,0,code]))
            received.append(conn.recv(4096));conn.close()
        thread=threading.Thread(target=broker,args=(0,));thread.start()
        client=app.MqttClient("127.0.0.1",listener.getsockname()[1],"addons","pw","cid","ccx_bridge/status").connect()
        client.publish("t/a","on",retain=True);client.close();thread.join(5)
        connect=received[0]
        self.assertEqual(connect[0],0x10)
        self.assertIn(b"\x00\x04MQTT\x04\xe6\x00\x3c",connect)  # v3.1.1, user+password+retained will+clean session
        for part in (b"cid",b"ccx_bridge/status",b"offline",b"addons",b"pw"):self.assertIn(part,connect)
        self.assertTrue(received[1].startswith(b"\x31\x07\x00\x03t/aon"))
        thread=threading.Thread(target=broker,args=(5,));thread.start()
        with self.assertRaises(ConnectionError):
            app.MqttClient("127.0.0.1",listener.getsockname()[1],None,None,"cid","s").connect()
        listener.close();thread.join(5)

    def test_supervisor_mqtt_service_lookup(self):
        class Conn:
            reply=(200,{"result":"ok","data":{"host":"core-mosquitto","port":1883,"ssl":False,"username":"addons","password":"pw"}})
            def __init__(self,*a,**k):pass
            def request(self,method,path,headers):Conn.seen=(method,path,headers["Authorization"])
            def getresponse(self):return SimpleNamespace(status=Conn.reply[0],read=lambda n:json.dumps(Conn.reply[1]).encode())
            def close(self):pass
        with patch.object(app.http.client,"HTTPConnection",Conn):
            self.assertEqual(app.supervisor_mqtt("tok"),{"host":"core-mosquitto","port":1883,"username":"addons","password":"pw"})
            self.assertEqual(Conn.seen,("GET","/services/mqtt","Bearer tok"))
            for reply in ((400,{}),(200,[]),(200,{"data":{"host":"h","ssl":True}})):
                Conn.reply=reply
                with self.assertRaises(ConnectionError):app.supervisor_mqtt("tok")


class ShowCollectorTests(unittest.TestCase):
    ZONES=[{"zone":0,"zone_id":30861,"serial":90130861,"name":"office","requested":{"flags":3,"level_x100":4950,"cct":2442},
            "confirmed":{"level_x100":4950,"source":"observed"}},
           {"zone":1,"zone_id":0,"serial":0,"name":"spare"}]
    STATUS_EXTRA={}
    PROGRAM={"serial":90130861,"programmed":True,"selected":True,"show":31779,"members":[30861],"presets":[],
             "shows":[{"id":31779,"knots":SHOW_31779}],"brightness_override_x100":None}

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        test=self
        class Gateway(StubGateway):
            program_code=200
            def request(self,path,method="GET",body=None,content_type=None,timeout=None):
                if path.startswith("/api/program"):
                    self.calls.append((method,path,timeout))
                    if self.fail:raise OSError("reset")
                    return self.program_code,"application/json",json.dumps(test.PROGRAM).encode()
                code,ct,raw=super().request(path,method,body,content_type)
                if path.startswith("/api/snapshot"):
                    data=json.loads(raw);data["devices"]={"zones":test.ZONES};data["status"].update(test.STATUS_EXTRA)
                    raw=json.dumps(data).encode()
                return code,ct,raw
        self.gateway=Gateway()
        self.panel=app.Panel(self.gateway,app.EventArchive(Path(self.tmp.name)/"events"))
        self.panel.track_programs=True
        self.ha=StubHomeAssistant("supervisor-token",["lutron_caseta"])
        self.mqtt=FakeMqtt()
        self.sensors=app.ShowSensors(self.panel,self.ha,lambda:self.mqtt,
                                     now=lambda tz:app.datetime(2026,10,28,19,35,tzinfo=tz))
    def tearDown(self): self.tmp.cleanup()

    def collect(self):
        self.panel.next_poll=0;self.panel.config_due=float("inf");self.panel.timezone_due=float("inf");self.panel.ketra_due=float("inf")
        return self.panel.archive_poll_once()

    def test_programming_reads_take_bounded_slots_and_feed_the_dashboard_cache(self):
        self.collect();self.collect()
        self.assertEqual(self.gateway.calls[-1],("GET","/api/program?zone=0&page=0",app.PROGRAM_TIMEOUT_S))
        self.assertEqual(self.panel.zone_programs[0][0]["show"],31779)
        calls=len(self.gateway.calls)
        self.assertEqual(json.loads(self.panel.proxy("program",[("zone","0"),("page","0")])[2])["show"],31779)
        self.assertEqual(len(self.gateway.calls),calls)
        self.panel.program_due=0;self.collect()  # zone 0 was just read and zone 1 has no serial
        self.assertTrue(self.gateway.calls[-1][1].startswith("/api/snapshot"))
        self.panel.track_programs=False;self.panel.program_attempts.clear();self.collect()
        self.assertTrue(self.gateway.calls[-1][1].startswith("/api/snapshot"))

    def test_programming_failures_defer_without_marking_monitoring_offline(self):
        self.collect()
        for failure in ("code","exception"):
            self.panel.program_attempts.clear();self.panel.program_due=0
            self.gateway.program_code,self.gateway.fail=(503,False) if failure=="code" else (200,True)
            with patch("app.time.monotonic",return_value=1000.0):self.collect()
            self.assertTrue(self.gateway.calls[-1][1].startswith("/api/program"))
            self.assertGreaterEqual(self.panel.program_due,1000+app.PROGRAM_SLOT_S)
            self.assertTrue(self.panel.online);self.assertIsNone(self.panel.last_error)
            self.assertNotIn(0,self.panel.zone_programs)
        self.gateway.fail=False
        with patch("app.time.monotonic",return_value=1001.0):self.collect()
        self.assertTrue(self.gateway.calls[-1][1].startswith("/api/snapshot"))

    def test_new_boot_discards_programming(self):
        self.collect();self.collect();self.assertIn(0,self.panel.zone_programs)
        with self.panel.lock:self.panel._events({"boot_id":99,"events":[]})
        self.assertEqual((self.panel.zone_programs,self.panel.program_attempts),({},{}))

    def test_sensors_publish_discovery_state_and_availability(self):
        self.sensors.step()
        self.assertTrue(self.panel.track_programs)
        self.assertEqual(self.mqtt.topics("ccx_bridge/status"),[("ccx_bridge/status","offline",True)])
        self.collect();self.collect()
        self.mqtt.messages.clear();self.sensors.step()
        configs=[c for c in self.mqtt.topics("/config") if "ccx_bridge_gateway" not in c[0]]
        self.assertEqual(len(configs),len(app.SHOW_SENSORS))
        self.assertTrue(all(c[0].startswith("homeassistant/sensor/ccx_bridge_30861/") and c[2] for c in configs))
        show=json.loads(next(c[1] for c in configs if "/active_show/" in c[0]))
        self.assertEqual((show["unique_id"],show["device"]["name"],show["device"]["serial_number"]),
                         ("ccx_bridge_30861_active_show","CCX Bridge office","90130861"))
        self.assertEqual(show["availability_topic"],"ccx_bridge/status")
        self.assertEqual(json.loads(next(c[1] for c in configs if "/target_cct/" in c[0]))["unit_of_measurement"],"K")
        (topic,payload,retain),=[m for m in self.mqtt.topics("/state") if "/zone/" in m[0]]
        state=json.loads(payload)
        self.assertEqual((state["attributes"]["output_backend"],state["attributes"]["output_held"]),("n4",False))
        self.assertEqual((topic,retain),("ccx_bridge/zone/30861/state",True))
        self.assertEqual((state["active_show"],state["target_cct"],state["requested_cct"]),("31779",2442,2442))
        self.assertEqual(state["attributes"]["time_zone"],"Europe/London")
        self.assertEqual(self.mqtt.topics("ccx_bridge/status"),[("ccx_bridge/status","online",True)])
        self.mqtt.messages.clear();self.sensors.step();self.assertEqual(self.mqtt.messages,[])  # unchanged: silent
        with self.panel.lock:
            data,at_=self.panel.cache["devices"];self.panel.cache["devices"]=({"zones":[]},at_-app.SNAPSHOT_STALE_S-1)
        self.sensors.step()
        self.assertEqual(len(self.mqtt.topics("/config")),len(app.SHOW_SENSORS))
        self.assertTrue(all(m[1]=="" and m[2] for m in self.mqtt.topics("/config")+self.mqtt.topics("/state")))
        self.assertEqual(self.mqtt.topics("ccx_bridge/status")[-1][1],"offline")

    def test_gateway_sensors_report_output_backend_and_zigbee_member_link(self):
        self.collect();self.sensors.step()
        configs=[c for c in self.mqtt.topics("/config") if c[0].startswith("homeassistant/sensor/ccx_bridge_gateway/")]
        self.assertEqual(len(configs),len(app.GATEWAY_SENSORS))
        output=json.loads(next(c[1] for c in configs if "/lighting_output/" in c[0]))
        self.assertEqual((output["unique_id"],output["entity_category"],output["device"]["name"]),
                         ("ccx_bridge_gateway_lighting_output","diagnostic","CCX Bridge Gateway"))
        state=json.loads(self.mqtt.topics("ccx_bridge/gateway/state")[-1][1])
        # Older gateways report no backend: they always write to N4 and have no Zigbee link.
        self.assertEqual((state["lighting_output"],state["zigbee_member_link"]),("n4","unknown"))
        self.STATUS_EXTRA={"output_backend":"direct_zigbee",
            "direct_zigbee":{"output_admitted":False,"qualified_for_deployment":False,"security_continuity_ready":False,
                             "authenticated_readback_ready":False,"endpoint_cache_epoch_ready":False,
                             "reason":"production_contract_unavailable","hello_online":True},
            "zigbee_uart":{"enabled":True,"online":True,"bidirectional":True,"state":"disarmed","radio":"off",
                           "role":"end_device","role_verified_claim":False,"boot_id":7,"valid_responses":3,
                           "identity_authenticated":False,"rf_membership_verified":False,"base_mac":"10:bd:a3:b1:5b:f0"}}
        self.collect();self.collect();self.mqtt.messages.clear();self.sensors.step()
        state=json.loads(self.mqtt.topics("ccx_bridge/gateway/state")[-1][1])
        self.assertEqual((state["lighting_output"],state["zigbee_member_link"]),("direct_zigbee_held","online"))
        self.assertEqual(state["attributes"]["output_reason"],"production_contract_unavailable")
        self.assertIs(state["attributes"]["direct_zigbee"]["hello_online"],True)
        self.assertIs(state["attributes"]["zigbee_member"]["rf_membership_verified"],False)
        self.assertNotIn("base_mac",state["attributes"]["zigbee_member"])
        zone=json.loads([m for m in self.mqtt.topics("/state") if "/zone/" in m[0]][-1][1])
        self.assertEqual((zone["attributes"]["output_backend"],zone["attributes"]["output_held"]),("direct_zigbee",True))
        self.STATUS_EXTRA={"zigbee_uart":{"enabled":True,"online":True,"bidirectional":False}}
        self.collect();self.collect();self.sensors.step()
        state=json.loads(self.mqtt.topics("ccx_bridge/gateway/state")[-1][1])
        self.assertEqual((state["lighting_output"],state["zigbee_member_link"]),("n4","offline"))

    HEALTH_STATUS={"gateway_uptime_ms":407405,"endpoint_online":True,"thread_role":2,"uart_framing_errors":13,
        "diagnostics":{"reset_reason":1,"heap_free":52828,"heap_largest":31744},
        "endpoint_health":{"present":True,"uptime_ms":422365,"reset_reason":4,"link_rx_crc":0},
        "endpoint_safety":{"present":True,"phase":"attached","faults":0,"router_count":18},
        "passive_touchbar":{"online":True,"bad_crc":0,"sidecar_health":{"reset_reason":14,"uptime_ms":5404532}},
        "direct_routing":{"resolved":7,"arming":{"node_resets":2}},
        "zigbee_link":{"restart_count":2},
        "cca":{"enabled":True,"ready":True,"online":True,"status_age_ms":120,"boot_id":77,"uptime_ms":None,
               "reset_reason":None,"heap_min":None,"reads_ok":900,"reads_failed":4,"restarts":1,"radio_present":True}}

    def test_health_values_come_only_from_what_the_gateway_reports(self):
        s=dict(self.HEALTH_STATUS)
        self.assertEqual(app.health_value(s,"endpoint_health.uptime_ms","uptime"),422)
        self.assertEqual(app.health_value(s,"endpoint_health.reset_reason","reset"),"panic")
        self.assertEqual(app.health_value(s,"passive_touchbar.sidecar_health.reset_reason","reset"),"power_glitch")
        self.assertEqual(app.health_value({"diagnostics":{"reset_reason":99}},"diagnostics.reset_reason","reset"),"code_99")
        self.assertEqual(app.health_value(s,"thread_role","role"),"child")
        self.assertEqual(app.health_value(s,"passive_touchbar.online","online"),"online")
        self.assertEqual(app.health_value(s,"endpoint_safety.phase","text"),"attached")
        self.assertEqual(app.health_value(s,"direct_routing.arming.node_resets","count"),2)
        self.assertEqual(app.health_value(s,"zigbee_link.restart_count","count"),2)
        # The role is the last HELLO's: it is not a reading while the endpoint is offline.
        self.assertIsNone(app.health_value(dict(s,endpoint_online=False),"thread_role","role"))
        # A block marked absent holds zeros, not readings.
        absent=dict(s,endpoint_health={"present":False,"uptime_ms":0,"reset_reason":0})
        self.assertIsNone(app.health_value(absent,"endpoint_health.uptime_ms","uptime"))
        self.assertIsNone(app.health_value(absent,"endpoint_health.reset_reason","reset"))
        for junk in (True,-1,1.5,"7",None,[1],2**53):
            self.assertIsNone(app.health_value({"uart_crc_errors":junk},"uart_crc_errors","count"))
        self.assertIsNone(app.health_value({"passive_touchbar":{"online":1}},"passive_touchbar.online","online"))
        self.assertIsNone(app.health_value({"diagnostics":7},"diagnostics.heap_min","bytes"))
        # The CCA node: health readings are null until its current boot has answered.
        cca={"cca":{"online":True,"uptime_ms":62000,"reset_reason":6,"heap_min":150000,"reads_failed":3,
                    "restarts":2,"radio_present":True}}
        self.assertEqual([app.health_value(cca,"cca."+k,kind) for k,kind in (("online","online"),("uptime_ms","uptime"),
            ("reset_reason","reset"),("heap_min","bytes"),("reads_failed","count"),("restarts","count"),("radio_present","present"))],
            ["online",62,"task_watchdog",150000,3,2,"present"])
        fresh={"cca":{"online":False,"uptime_ms":None,"reset_reason":None,"heap_min":None,"radio_present":False}}
        self.assertEqual([app.health_value(fresh,"cca."+k,kind) for k,kind in (("online","online"),("uptime_ms","uptime"),
            ("reset_reason","reset"),("heap_min","bytes"),("radio_present","present"))],["offline",None,None,None,"absent"])
        self.assertIsNone(app.health_value({"cca":{"radio_present":1}},"cca.radio_present","present"))
        self.assertEqual(app.HEALTH_DEVICES["cca"],("CCX Bridge CCA node","CCA shade radio"))
        self.assertEqual(app.health_state(None),{})
        self.assertEqual(set(app.health_state({})),{f"{g}_{k}" for g,k,*_ in app.HEALTH_SENSORS})
        self.assertEqual(len(set((g,k) for g,k,*_ in app.HEALTH_SENSORS)),len(app.HEALTH_SENSORS))
        self.assertTrue(all(kind in app.HEALTH_KINDS and g in app.HEALTH_DEVICES for g,_,_,_,kind in app.HEALTH_SENSORS))

    def test_health_sensors_announce_reported_values_and_publish_once_a_minute(self):
        health=lambda:[c for c in self.mqtt.topics("/config") if "/ccx_bridge_health_" in c[0]]
        self.collect();self.sensors.step()
        self.assertEqual(health(),[])  # a gateway that reports none of it announces no sensors
        self.assertIsNone(json.loads(self.mqtt.topics("ccx_bridge/health/state")[-1][1])["zigbee_restarts"])
        self.STATUS_EXTRA=self.HEALTH_STATUS
        with patch("app.time.monotonic",return_value=5000.0):
            self.collect();self.collect();self.mqtt.messages.clear();self.sensors.step()
        configs={c[0]:json.loads(c[1]) for c in health()}
        self.assertEqual(len(configs),22)  # one per reading in HEALTH_STATUS; the CCA node's null health is not announced
        radio=configs["homeassistant/sensor/ccx_bridge_health_cca/radio/config"]
        self.assertEqual((radio["device"]["name"],radio["device"]["via_device"]),("CCX Bridge CCA node","ccx_bridge_gateway"))
        self.assertNotIn("state_class",radio)
        self.assertNotIn("homeassistant/sensor/ccx_bridge_health_cca/uptime/config",configs)
        self.assertTrue(all(c[2] for c in health()))
        framing=configs["homeassistant/sensor/ccx_bridge_health_endpoint/link_framing_errors/config"]
        self.assertEqual((framing["unique_id"],framing["state_class"],framing["entity_category"],framing["availability_topic"]),
                         ("ccx_bridge_health_endpoint_link_framing_errors","total_increasing","diagnostic","ccx_bridge/status"))
        self.assertEqual((framing["device"]["identifiers"],framing["device"]["via_device"]),(["ccx_bridge_endpoint"],"ccx_bridge_gateway"))
        uptime=configs["homeassistant/sensor/ccx_bridge_health_gateway/uptime/config"]
        self.assertEqual((uptime["unit_of_measurement"],uptime["device_class"],uptime["state_class"]),("s","duration","measurement"))
        self.assertEqual(uptime["device"]["identifiers"],["ccx_bridge_gateway"]);self.assertNotIn("via_device",uptime["device"])
        self.assertNotIn("state_class",configs["homeassistant/sensor/ccx_bridge_health_endpoint/reset_reason/config"])
        (topic,payload,retain),=self.mqtt.topics("ccx_bridge/health/state")
        state=json.loads(payload)
        self.assertTrue(retain)
        self.assertEqual((state["gateway_uptime"],state["endpoint_reset_reason"],state["endpoint_thread_role"],state["sniffer_link"],
                          state["sniffer_reset_reason"],state["zigbee_restarts"],state["endpoint_link_framing_errors"]),
                         (407,"panic","child","online","power_glitch",2,13))
        self.assertIsNone(state["zigbee_uptime"])  # not reported: null, and never announced
        self.assertEqual((state["cca_link"],state["cca_radio"],state["cca_reads_failed"],state["cca_restarts"],state["cca_uptime"]),
                         ("online","present",4,1,None))
        # A change inside the minute waits; after the minute it is sent, with a vanished reading as null.
        self.STATUS_EXTRA=dict(self.HEALTH_STATUS,uart_framing_errors=14,endpoint_health={"present":False})
        with patch("app.time.monotonic",return_value=5030.0):
            self.collect();self.collect();self.mqtt.messages.clear();self.sensors.step()
        self.assertEqual((health(),self.mqtt.topics("ccx_bridge/health/state")),([],[]))
        with patch("app.time.monotonic",return_value=5061.0):
            self.sensors.step()
        state=json.loads(self.mqtt.topics("ccx_bridge/health/state")[-1][1])
        self.assertEqual((state["endpoint_link_framing_errors"],state["endpoint_uptime"],state["endpoint_reset_reason"]),(14,None,None))
        self.assertEqual(health(),[])
        with patch("app.time.monotonic",return_value=5200.0):
            self.mqtt.messages.clear();self.sensors.step()
        self.assertEqual(self.mqtt.topics("ccx_bridge/health/state"),[])  # unchanged: silent
        # A reading that first appears later is announced then, and the state follows at once.
        self.STATUS_EXTRA=dict(self.STATUS_EXTRA,zigbee_node_health={"uptime_ms":88571,"reset_reason":3})
        with patch("app.time.monotonic",return_value=5201.0):
            self.collect();self.collect();self.mqtt.messages.clear();self.sensors.step()
        self.assertEqual(sorted(c[0].rsplit("/",2)[1] for c in health()),["reset_reason","uptime"])
        self.assertEqual(json.loads(self.mqtt.topics("ccx_bridge/health/state")[-1][1])["zigbee_reset_reason"],"software")

    def test_zigbee_observed_restarts_are_separate_from_gateway_resets(self):
        def sample(observed, requested):
            return {"zigbee_link":{"restart_count":observed},
                    "direct_routing":{"arming":{"node_resets":requested}}}
        # Ordinary B2 reboot, gateway-requested B2 reset, then gateway restart.
        for status, expected in ((sample(0,0),(0,0)),(sample(1,0),(1,0)),
                                 (sample(2,1),(2,1)),(sample(0,0),(0,0))):
            with self.subTest(status=status):
                observed=app.health_state(status)["zigbee_restarts"]
                requested=app.gateway_state(status)["attributes"]["zigbee_node"]["node_resets"]
                self.assertEqual((observed,requested),expected)

        older={"direct_routing":{"arming":{"node_resets":7}}}
        for status in (older,dict(older,zigbee_link={}),
                       *(dict(older,zigbee_link={"restart_count":bad}) for bad in (None,True,-1,"7"))):
            self.assertIsNone(app.health_state(status)["zigbee_restarts"])
            self.assertEqual(app.gateway_state(status)["attributes"]["zigbee_node"]["node_resets"],7)

        # A previously discovered sensor becomes unknown when the field disappears.
        self.sensors.client=self.mqtt
        with patch("app.time.monotonic",return_value=5000.0):self.sensors.publish_health(sample(1,0))
        with patch("app.time.monotonic",return_value=5061.0):self.sensors.publish_health(older)
        self.assertEqual([json.loads(m[1])["zigbee_restarts"] for m in self.mqtt.topics("ccx_bridge/health/state")],[1,None])
        # A fresh app instance announces the existing Zigbee diagnostic as unknown on an older gateway.
        fresh=app.ShowSensors(None,None,None);fresh.client=self.mqtt
        self.mqtt.messages.clear()
        with patch("app.time.monotonic",return_value=5100.0):fresh.publish_health(older)
        self.assertEqual([m[0] for m in self.mqtt.topics("/config")],
                         ["homeassistant/sensor/ccx_bridge_health_zigbee/restarts/config"])
        self.assertIsNone(json.loads(self.mqtt.topics("ccx_bridge/health/state")[-1][1])["zigbee_restarts"])

    def test_diagnostic_labels_keep_mqtt_entity_identity(self):
        configs={topic:json.loads(payload) for topic,payload in self.sensors.gateway_discovery()}
        monitor=configs["homeassistant/sensor/ccx_bridge_gateway/zigbee_member_link/config"]
        self.assertEqual((monitor["name"],monitor["unique_id"],monitor["state_topic"],monitor["value_template"]),
                         ("Optional Zigbee UART monitor","ccx_bridge_gateway_zigbee_member_link",
                          "ccx_bridge/gateway/state","{{ value_json.zigbee_member_link }}"))
        self.assertEqual(monitor["device"]["identifiers"],["ccx_bridge_gateway"])
        for group,key,name,path,kind in app.HEALTH_SENSORS:
            if (group,key) not in (("zigbee","restarts"),("sniffer","frames")):
                continue
            topic,payload=self.sensors.health_discovery(group,key,name,kind)
            config=json.loads(payload)
            self.assertEqual(topic,f"homeassistant/sensor/ccx_bridge_health_{group}/{key}/config")
            self.assertEqual((config["unique_id"],config["state_topic"],config["value_template"]),
                             (f"ccx_bridge_health_{group}_{key}","ccx_bridge/health/state",f"{{{{ value_json.{group}_{key} }}}}"))
            self.assertEqual((config["device"]["identifiers"],config["device"]["via_device"]),
                             ([f"ccx_bridge_{group}"],"ccx_bridge_gateway"))
            self.assertEqual(config["state_class"],"total_increasing")
            self.assertNotIn("object_id",config);self.assertNotIn("suggested_object_id",config)
            if group=="sniffer":
                self.assertEqual((name,path),("UART frames received","passive_touchbar.wire_frames"))
        self.assertNotIn("object_id",monitor);self.assertNotIn("suggested_object_id",monitor)
        self.assertEqual(app.health_state({"passive_touchbar":{"wire_frames":50,"b1_frames":20}})["sniffer_frames"],50)

    def test_gateway_timezone_overrides_home_assistant_for_show_targets(self):
        self.collect();self.collect();self.sensors.step()
        with self.panel.lock:
            self.panel.cache["timezone"] = ({"timezone":"UTC0"}, app.time.monotonic())
        self.mqtt.messages.clear();self.sensors.step()
        state=json.loads(self.mqtt.topics("/state")[-1][1])
        self.assertEqual(state["attributes"]["time_zone"],"UTC")
        with self.panel.lock:
            self.panel.cache["timezone"] = ({"timezone":"America/Los_Angeles"}, app.time.monotonic())
        self.mqtt.messages.clear();self.sensors.step()
        state=json.loads(self.mqtt.topics("/state")[-1][1])
        self.assertEqual(state["attributes"]["time_zone"],"America/Los_Angeles")
        with self.panel.lock:
            self.panel.cache["timezone"] = ({"timezone":"unsupported-posix"}, app.time.monotonic())
        self.mqtt.messages.clear();self.sensors.step()
        state=json.loads(self.mqtt.topics("/state")[-1][1])
        self.assertIsNone(state["attributes"]["time_zone"])
        self.assertIsNone(state["target_cct"])

    def test_sensors_reconnect_and_stop_program_reads_without_a_broker(self):
        self.sensors.step();self.mqtt.fail=True;self.sensors.step()
        self.assertIsNone(self.sensors.client);self.assertTrue(self.mqtt.closed)
        self.assertFalse(self.panel.track_programs)
        attempts=[]
        def refused():
            attempts.append(1);raise ConnectionError("no broker")
        self.sensors.connect=refused;self.sensors.retry_at=0
        with self.assertLogs("c6-management","WARNING"):self.sensors.step()
        self.sensors.step();self.assertEqual(len(attempts),1)  # backed off
        self.assertFalse(self.panel.track_programs)


# Sitting Room's show as transferred on 2026-10-28 (30% overnight, 100% / 3000 K by day).
SITTING_SHOW=[{"minute":240,"level":19123,"cct":1800,"field2":25},{"minute":377,"level":25717,"cct":1980,"field2":25},
              {"minute":600,"level":65279,"cct":3000,"field2":27},{"minute":1020,"level":65279,"cct":3000,"field2":27},
              {"minute":1206,"level":25717,"cct":1980,"field2":25},{"minute":1320,"level":19123,"cct":1800,"field2":25}]


def light(state,brightness=None,kelvin=None,zone_id="31467"):
    return {"entity_id":"light.lamp","name":"sitting room lamp","state":state,"brightness":brightness,
            "color_temp_kelvin":kelvin,"zone_id":zone_id,"serial":None,"area":"Sitting Room"}


def bridged(level,source="observed",seq=1,requested=None,at_ms=99_000,color=None,last_command_ms=50_000):
    confirmed={"level_x100":level,"source":source,"seq":seq,"at_ms":at_ms}
    if color: confirmed["color"]=color
    return {"zone":1,"zone_id":31467,"serial":90131467,"name":"Sitting Room A20","n4_group":"Sitting Room",
            "requested":requested,"confirmed":confirmed,"last_command_ms":last_command_ms,"last_confirmed_ms":at_ms}


LEAP_DIAG={"data":{"bridge_data":{
    "areas":{"3":{"id":"3","name":"Home","parent_id":None},"1077":{"id":"1077","name":"Second Floor","parent_id":"3"},
             "2710":{"id":"2710","name":"Office","parent_id":"1077"},"9":{"id":"9","name":"Loop","parent_id":"9"}},
    "devices":{"30861":{"zone":"30861","device_name":"office lamp","area":"2710","type":"SpectrumTune","white_tuning_range":{"Min":1400,"Max":10000},"warm_dim":False},
               "1208":{"zone":None,"button_groups":["1219"],"control_station_name":"stairs top","device_name":"Position 2","area":"2710","model":"HRST-HN4B-XX"},
               "12742":{"zone":None,"button_groups":["12745"],"control_station_name":"Bedside","device_name":"Position 2","area":"2710","model":"PJ2-4B-XXX-L31","type":"Pico4Button","serial":82324321},
               "12767":{"zone":None,"button_groups":["12770"],"control_station_name":"nursery","model":"PJ2-4B-XXX-L31","type":"Pico4Button","serial":"82324361"},
               "1215":{"zone":None,"type":"KeypadLED","parent_device":"1208"}}}}}


class LeapDataTests(unittest.TestCase):
    def test_processor_areas_zones_and_keypads(self):
        d=app.HomeAssistant.leap_data(LEAP_DIAG)
        self.assertEqual(d["areas"]["2710"],{"name":"Office","path":"Second Floor › Office"})
        self.assertEqual(d["areas"]["9"]["name"],"Loop")  # a parent loop ends the walk
        self.assertEqual(d["zones"]["30861"],{"name":"office lamp","area":"2710","type":"SpectrumTune","tuning":[1400,10000],"warm_dim":False})
        self.assertEqual(list(d["keypads"]),["1208","12742","12767"])
        self.assertEqual(d["keypads"]["12742"],{"name":"Bedside","device":"Position 2","area":"2710","model":"PJ2-4B-XXX-L31","type":"Pico4Button","serial":82324321})
        self.assertIsNone(d["keypads"]["1208"]["serial"])
        self.assertIsNone(d["keypads"]["12767"]["serial"],"a serial that is not an integer is not trusted as a CCA device ID")
        with self.assertRaises(ValueError):
            app.HomeAssistant.leap_data({"data":{}})

    def test_leap_is_read_from_diagnostics_and_failure_is_quiet(self):
        ha=app.HomeAssistant("token",["lutron_caseta"])
        lights=[{"entity_id":"light.a","integration":"lutron_caseta","entry":"01KGXVXX45YH9NMBFVWCVHQYRK"}]
        with patch.object(ha,"request",return_value=json.dumps(LEAP_DIAG).encode()) as req:
            self.assertIn("2710",ha.leap(lights)["areas"])
            ha.leap(lights)
        self.assertEqual(req.call_count,1)  # cached
        self.assertEqual(req.call_args[0][1],"/diagnostics/config_entry/01KGXVXX45YH9NMBFVWCVHQYRK")
        ha.leap_cache=None
        with patch.object(ha,"request",side_effect=ValueError("Home Assistant returned HTTP 401")):
            self.assertIn("401",ha.leap(lights)["error"])
        ha.leap_cache=None
        self.assertIn("error",ha.leap([{"integration":"lutron_caseta","entry":"../x"}]))


class ProgramEventTests(unittest.TestCase):
    def test_newest_programming_event_per_zone(self):
        latest={}
        app.note_program_event(latest,{"stage":"program-installed","zone":3,"wall_ms":1000})
        app.note_program_event(latest,{"stage":"program-rejected","zone":3,"wall_ms":500})
        app.note_program_event(latest,{"stage":"requested","zone":3,"wall_ms":2000})
        app.note_program_event(latest,{"stage":"program-rejected","zone":4,"ha_received_at":"2026-11-01T00:00:00+00:00"})
        self.assertEqual(latest[3],{"stage":"program-installed","wall_ms":1000})
        self.assertEqual(latest[4]["stage"],"program-rejected")

    def test_archive_remembers_programming_across_restarts(self):
        with tempfile.TemporaryDirectory() as root:
            archive=app.EventArchive(root)
            archive.record({"boot_id":"a","events":[{"id":1,"stage":"program-installed","zone":7,"wall_ms":1234},{"id":2,"stage":"requested","zone":7}]})
            self.assertEqual(app.EventArchive(root).program_events(),{7:{"stage":"program-installed","wall_ms":1234}})


class ZoneSummaryTests(unittest.TestCase):
    def program(self,selected=True,override=None):
        return app.show_program({"selected":selected,"show":31779 if selected else 0,"programmed":True,
                                 "brightness_override_x100":override,"shows":[{"id":31779,"knots":SITTING_SHOW}]})

    def statuses(self,summary):
        return {c["key"]:c["status"] for c in summary["checks"]}

    def test_disabled_zone_is_not_reported_as_out_of_sync(self):
        zone=dict(bridged(0,color={"cct":2700}),disabled=True)
        s=app.zone_summary(zone,self.program(False),10,at(14,28),light("on",128,2700),100_000)
        self.assertEqual((s["disabled"],s["verdict"]["tone"],[c["key"] for c in s["checks"]]),(True,"info",["disabled"]))
        self.assertIn("Disabled",s["verdict"]["title"])
        self.assertFalse(app.zone_summary(bridged(5000),self.program(False),10,at(14,28),light("on",128,2700),100_000)["disabled"])

    def test_small_differences_count_as_in_sync(self):
        # Within 2 points of brightness and 10 mired of colour is in sync; beyond is flagged.
        near=app.zone_summary(bridged(5000,color={"cct":2700}),self.program(False),10,at(14,28),light("on",130,2750),100_000)
        self.assertEqual(self.statuses(near)["lutron"],"good")
        self.assertEqual(near["verdict"]["tone"],"good")
        dim=app.zone_summary(bridged(5000,color={"cct":2700}),self.program(False),10,at(14,28),light("on",135,2700),100_000)
        self.assertEqual(self.statuses(dim)["lutron"],"warn")
        warm=app.zone_summary(bridged(5000,color={"cct":2700}),self.program(False),10,at(14,28),light("on",128,3000),100_000)
        self.assertEqual(self.statuses(warm)["lutron"],"warn")
        self.assertTrue(app.cct_close(5000,5240))
        self.assertFalse(app.cct_close(2700,2800))

    def test_direct_zigbee_readings_are_compared_for_seven_minutes(self):
        direct={"backend":"direct_zigbee","admitted":True,"reason":None,"fallback":False}
        old=bridged(5000,color={"cct":2700},at_ms=100_000-300_000+400_000)
        s=app.zone_summary(dict(old,confirmed=dict(old["confirmed"],at_ms=100_000)),self.program(False),10,at(14,28),light("on",128,2700),400_000,direct)
        self.assertEqual(s["verdict"]["tone"],"good")
        self.assertEqual(s["stale_ms"],420_000)
        self.assertEqual(s["checks"][0]["key"],"output")
        none=app.zone_summary(dict(old,confirmed=None),self.program(False),10,at(14,28),light("on",128,2700),400_000,direct)
        self.assertEqual(none["verdict"]["title"],"Waiting for a lamp reading")

    def test_lamp_on_while_lutron_off_is_out_of_sync(self):
        # Office after the 12:32 power cut: N4 at 100%, Lutron off, no command since boot.
        s=app.zone_summary(bridged(10000),self.program(False),10,at(14,28),light("off"),100_000)
        self.assertEqual(s["verdict"]["tone"],"bad")
        self.assertEqual(s["verdict"]["title"],"Lamp is on at 100%, Lutron shows off")
        self.assertEqual(self.statuses(s)["show"],"info")
        self.assertIsNone(s["sent"])
        both_off=app.zone_summary(bridged(0),self.program(False),10,at(14,28),light("off"),100_000)
        self.assertEqual((both_off["verdict"]["tone"],self.statuses(both_off)["lutron"]),("good","good"))
        lamp_off=app.zone_summary(bridged(0),self.program(False),10,at(14,28),light("on",255),100_000)
        self.assertEqual(lamp_off["verdict"]["title"],"Lutron shows on, lamp is off")

    def test_show_running_compares_lamp_with_the_show_not_lutrons_keyframe(self):
        # 09:16:52: the show calls for 88.40% / 2803 K; Lutron reports the 10:00 keyframe (100%, 3000 K).
        local=at(9,16)+52_000
        sent={"flags":0x0b,"level_x100":8840,"cct":2803,"vibrancy":27,"seq":16,"transition_ms":0,"delay_ms":0}
        zone=bridged(8840,"observed",16,sent,color={"power":True,"cct":2803,"x":0,"y":0,"vibrancy":27})
        s=app.zone_summary(zone,self.program(),10,local,light("on",255,3000),100_000)
        self.assertEqual(s["verdict"],{"tone":"good","title":"In sync · following Natural Show"})
        self.assertEqual(self.statuses(s),{"lutron":"info","hub":"good","show":"good"})
        self.assertEqual((s["show"]["target"]["level_x100"],s["show"]["target"]["cct"]),(8840,2803))
        self.assertEqual(s["show"]["next"],{"minute":600,"level_x100":10000,"cct":3000})
        self.assertEqual((s["show"]["curve"][0]["minute"],s["show"]["curve"][-1]["minute"],len(s["show"]["curve"])),(0,1440,97))
        self.assertEqual(s["show"]["curve"][16]["level_x100"],3000)  # 04:00, still the overnight level
        self.assertEqual(s["lamp"]["cct"],2803)
        drift=app.zone_summary(bridged(7000,"observed",16,sent),self.program(),10,local,light("on",255,3000),100_000)
        self.assertEqual(drift["verdict"]["title"],"Show calls for 88.4%, lamp at 70%")
        warm=app.zone_summary(bridged(8840,"observed",16,sent,color={"cct":2700}),self.program(),10,local,light("on",255),100_000)
        self.assertEqual(warm["verdict"]["title"],"Show calls for 2803 K, lamp at 2700 K")
        override=app.zone_summary(bridged(10000,"observed",16,dict(sent,level_x100=10000),color={"cct":2803}),self.program(override=10000),10,local,light("on",255),100_000)
        self.assertEqual(self.statuses(override)["show"],"good")
        self.assertEqual(override["show"]["target"]["show_level_x100"],8840)

    def test_fixed_level_needs_lamp_and_lutron_to_agree(self):
        sent={"flags":0x05,"level_x100":7000,"x":3457,"y":3585,"seq":240,"transition_ms":0,"delay_ms":0}
        ok=app.zone_summary(bridged(7000,"observed",240,sent,color={"cct":2800}),self.program(False),10,at(9,20),light("on",179,2800),100_000)
        self.assertEqual(ok["verdict"]["title"],"In sync")  # 179/255 is 70.2%
        self.assertEqual(ok["sent"]["xy"],[0.3457,0.3585])
        off_by=app.zone_summary(bridged(7000,"observed",240,sent),self.program(False),10,at(9,20),light("on",128),100_000)
        self.assertEqual(off_by["verdict"],{"tone":"warn","title":"Lamp at 70%, Lutron shows 50.2%"})
        # Lutron is the reference: lamp reports never move the processor's zone level.
        mismatch=next(c for c in off_by["checks"] if c["key"]=="lutron")
        self.assertIn("processor last commanded",mismatch["detail"])
        self.assertIn("won't follow the lamp",mismatch["detail"])
        moving=bridged(3000,"observed",240,dict(sent,transition_ms=10_000),last_command_ms=95_000)
        self.assertEqual(self.statuses(app.zone_summary(moving,self.program(False),10,at(9,20),light("on",179),100_000))["hub"],"wait")

    def test_unknowns_never_claim_sync(self):
        legacy=bridged(5000,requested=5000);legacy.pop("last_command_ms")
        s=app.zone_summary(legacy,None,None,at(12),None,100_000)
        self.assertEqual(s["sent"]["level_x100"],5000)
        self.assertEqual(self.statuses(s)["lutron"],"unknown")
        self.assertEqual(self.statuses(s)["show"],"unknown")
        self.assertEqual(s["verdict"]["tone"],"info")
        stale=app.zone_summary(bridged(5000,at_ms=1000),None,None,at(12),light("on",128),300_000)
        self.assertEqual(stale["verdict"],{"tone":"warn","title":"No recent reading from the hub"})
        empty=app.zone_summary({"zone":3,"confirmed":None},None,None,None,light("unavailable"),1)
        self.assertEqual(empty["verdict"]["tone"],"wait")

    def test_lights_match_by_zone_then_serial_then_name(self):
        lights=[light("on",1,zone_id="1"),dict(light("on",2,zone_id=None),serial="90131467",name="other"),
                dict(light("on",3,zone_id=None),name="Sitting Room A20")]
        self.assertEqual(app.match_light({"zone_id":1,"serial":90131467},lights)["brightness"],1)
        self.assertEqual(app.match_light({"zone_id":5,"serial":90131467},lights)["brightness"],2)
        self.assertEqual(app.match_light({"zone_id":5,"name":"sitting room a20"},lights)["brightness"],3)
        self.assertIsNone(app.match_light({"zone_id":5},lights))

    def test_unavailable_evidence_is_never_counted_as_a_match(self):
        sent={"flags":0x03,"level_x100":8840,"cct":2803,"seq":16,"transition_ms":0,"delay_ms":0}
        local=at(9,16)+52_000
        applied=app.zone_summary(bridged(8840,"applied",16,sent),self.program(),10,local,light("on",255),100_000)
        self.assertEqual(applied["verdict"]["tone"],"wait")
        self.assertNotIn("good",self.statuses(applied).values())
        no_lamp=bridged(8840,requested=sent);no_lamp["confirmed"]=None;no_lamp["last_confirmed_ms"]=0
        result=app.zone_summary(no_lamp,self.program(),10,local,light("on",255),100_000)
        self.assertIsNone(result["lamp"])
        self.assertEqual(self.statuses(result)["show"],"wait")
        no_color=app.zone_summary(bridged(8840,"observed",16,sent),self.program(),10,local,light("on",255),100_000)
        # Brightness is compared everywhere; colour only when both sides report it.
        self.assertEqual(self.statuses(no_color)["show"],"good")
        self.assertIn("colour not compared",next(c for c in no_color["checks"] if c["key"]=="show")["detail"])
        fixed_no_color=app.zone_summary(bridged(5000),self.program(False),10,local,light("on",128,2800),100_000)
        self.assertEqual(self.statuses(fixed_no_color)["lutron"],"good")
        self.assertIn("colour not compared",next(c for c in fixed_no_color["checks"] if c["key"]=="lutron")["detail"])
        no_brightness=app.zone_summary(bridged(8840,"observed",16,sent,color={"cct":2803}),self.program(),10,local,light("on"),100_000)
        self.assertEqual(self.statuses(no_brightness)["lutron"],"unknown")
        self.assertNotEqual(no_brightness["verdict"]["tone"],"good")
        no_seq=bridged(5000,"observed",None,{"flags":1,"level_x100":5000},at_ms=0)
        summary=app.zone_summary(no_seq,self.program(False),10,local,light("on",128),1000)
        self.assertFalse(any("confirmed command #None" in c["title"] for c in summary["checks"]))
        self.assertEqual(summary["lamp"]["age_ms"],1000)

    def test_ambiguous_identifiers_never_select_an_arbitrary_light(self):
        a=light("on",128);b=dict(a,entity_id="light.other")
        self.assertIsNone(app.match_light({"zone_id":31467},[a,b]))
        a=dict(a,zone_id=None,serial="90131467");b=dict(b,zone_id=None,serial="90131467")
        self.assertIsNone(app.match_light({"serial":90131467},[a,b]))
        self.assertIsNone(app.match_light({"name":"sitting room lamp"},[a,b]))

    def test_output_backend_parsing(self):
        self.assertEqual(app.output_state({}),{"backend":"n4","admitted":True,"reason":None,"fallback":False})
        self.assertEqual(app.output_state({"output_backend":"n4","direct_zigbee":{"output_admitted":False}})["admitted"],True)
        held=app.output_state({"output_backend":"direct_zigbee","direct_zigbee":{"output_admitted":False,"reason":"production_contract_unavailable"}})
        self.assertEqual(held,{"backend":"direct_zigbee","admitted":False,"reason":"production_contract_unavailable","fallback":False})
        self.assertFalse(app.output_state({"output_backend":"direct_zigbee"})["admitted"])
        self.assertFalse(app.output_state({"output_backend":"direct_zigbee","direct_zigbee":{"output_admitted":"true"}})["admitted"])
        self.assertTrue(app.output_state({"output_backend":"direct_zigbee","direct_zigbee":{"output_admitted":True}})["admitted"])
        self.assertEqual(app.output_state({"output_backend":"mystery"}),{"backend":"unknown","admitted":False,"reason":"mystery","fallback":False})
        self.assertEqual(app.output_state(None)["backend"],"unknown")
        self.assertEqual([app.zigbee_link_state(s) for s in ({},{"zigbee_uart":{"enabled":False}},
                          {"zigbee_uart":{"enabled":True,"online":True,"bidirectional":True}},
                          {"zigbee_uart":{"enabled":True,"online":True,"bidirectional":False}},{"zigbee_uart":{"enabled":"yes"}})],
                         ["unknown","not_enabled","online","offline","unknown"])

    def test_backend_hold_attributes(self):
        held={"output_backend":"n4","backend":{"mode":"hybrid","phase":"waiting_epoch_drain","switches":0,
              "hold_reason":"endpoint_admission","admission":"boot_hold","epoch_stage":"idle","epoch_frames_sent":0,
              "output_owner":"none"},"direct_zigbee":{"output_admitted":False,"reason":"held"}}
        a=app.gateway_state(held)["attributes"]
        self.assertEqual((a["backend_hold_reason"],a["backend_output_owner"],a["backend_admission"]),
                         ("endpoint_admission","none","boot_hold"))
        old=app.gateway_state({"output_backend":"n4","backend":{"mode":"hybrid","phase":"n4","switches":2}})["attributes"]
        self.assertEqual((old["backend_hold_reason"],old["backend_output_owner"],old["backend_admission"]),(None,None,None))
        junk=app.gateway_state({"output_backend":"n4","backend":{"hold_reason":["x"],"output_owner":7,"admission":"y"*80}})["attributes"]
        self.assertIsNone(junk["backend_hold_reason"]); self.assertIsNone(junk["backend_output_owner"])
        self.assertLessEqual(len(junk["backend_admission"] or ""),32)

    def test_hybrid_fallback_is_reported(self):
        status={"output_backend":"n4","backend":{"mode":"hybrid","phase":"n4","switches":2},
                "direct_zigbee":{"output_admitted":False,"reason":"node_unavailable"},
                "direct_routing":{"session_ready":False,"admitted":False,"reason":"node_unavailable","lamps":4,"uncertain":1}}
        out=app.output_state(status)
        self.assertEqual(out,{"backend":"n4","admitted":True,"reason":"node_unavailable","fallback":True})
        g=app.gateway_state(status)
        self.assertEqual(g["lighting_output"],"n4_fallback")
        self.assertEqual((g["attributes"]["backend_phase"],g["attributes"]["backend_switches"]),("n4",2))
        self.assertEqual(g["attributes"]["direct_routing"]["uncertain"],1)
        direct=dict(status,output_backend="direct_zigbee",backend={"mode":"hybrid","phase":"direct","switches":3},
                    direct_zigbee={"output_admitted":True,"reason":"admitted"})
        self.assertEqual(app.gateway_state(direct)["lighting_output"],"direct_zigbee")
        self.assertFalse(app.output_state({"output_backend":"n4","backend":{"mode":"n4"}})["fallback"])
        self.assertIsNone(g["attributes"]["zigbee_node"])
        armed=dict(status,direct_routing=dict(status["direct_routing"],arming={"state":"record_mismatch","enrolled":True,"node_resets":2},
                                              firmware={"transfer":"idle","offset":0,"size":0}))
        self.assertEqual(app.gateway_state(armed)["attributes"]["zigbee_node"],
                         {"arming":"record_mismatch","enrolled":True,"node_resets":2,"firmware_transfer":"idle"})

    def test_held_direct_output_never_claims_delivery_or_a_lamp_reading(self):
        held={"backend":"direct_zigbee","admitted":False,"reason":"production_contract_unavailable"}
        cmd={"flags":1,"level_x100":5000,"seq":4}
        # A reading left over from N4 must not be shown as the lamp's state on the Zigbee output.
        s=app.zone_summary(bridged(5000,requested=cmd),self.program(False),10,at(12),light("on",128),100_000,held)
        self.assertEqual(s["verdict"],{"tone":"bad","title":"Lighting output held: direct Zigbee not admitted"})
        self.assertIsNone(s["lamp"]);self.assertTrue(s["sent"]["held"]);self.assertEqual(s["output"],"direct_zigbee")
        self.assertEqual(self.statuses(s)["output"],"bad");self.assertNotIn("hub",self.statuses(s))
        self.assertNotIn("good",self.statuses(s).values())
        normal=app.zone_summary(bridged(5000,requested=cmd),self.program(False),10,at(12),light("on",128),100_000)
        self.assertFalse(normal["sent"]["held"]);self.assertNotIn("output",self.statuses(normal))
        unknown=app.zone_summary(bridged(5000,requested=cmd),self.program(False),10,at(12),light("on",128),100_000,
                                 {"backend":"unknown","admitted":False,"reason":"mystery"})
        self.assertEqual(unknown["verdict"]["tone"],"wait");self.assertIsNone(unknown["lamp"])
        admitted=app.zone_summary(bridged(5000,requested=cmd),self.program(False),10,at(12),light("on",128),100_000,
                                  {"backend":"direct_zigbee","admitted":True,"reason":None})
        # Admitted direct output reads the lamp over Zigbee: the reading is compared.
        self.assertEqual(admitted["lamp"]["level_x100"],5000);self.assertFalse(admitted["sent"]["held"])
        self.assertEqual(self.statuses(admitted)["hub"],"good");self.assertNotEqual(admitted["verdict"]["title"],"Lamp state unavailable on this output")
        # A steady lamp is read every 5 minutes: a 4-minute-old direct reading is current, a 4-minute-old N4 one is not.
        aged=bridged(5000,requested=cmd,at_ms=160_000)
        d=app.zone_summary(aged,self.program(False),10,at(12),light("on",128),400_000,{"backend":"direct_zigbee","admitted":True,"reason":None})
        self.assertIsNotNone(d["lamp"]);self.assertNotIn("fresh",self.statuses(d))
        n=app.zone_summary(aged,self.program(False),10,at(12),light("on",128),400_000)
        self.assertEqual(self.statuses(n)["fresh"],"warn")

    def test_zone_route_reports_the_output_backend(self):
        panel=app.Panel(StubGateway(),app.EventArchive(tempfile.mkdtemp()))
        panel.cache["devices"]=({"config_hash":7,"zones":[bridged(10000)]},app.time.monotonic())
        panel.cache["status"]=({"config_hash":7,"gateway_uptime_ms":100_000,"output_backend":"direct_zigbee",
                                "direct_zigbee":{"output_admitted":False,"reason":"production_contract_unavailable"}},app.time.monotonic())
        result=panel.zone_summaries({"available":True,"lights":[light("off")]},lambda tz:(at(14,28),"UTC"))
        self.assertEqual(result["output"]["backend"],"direct_zigbee");self.assertFalse(result["output"]["admitted"])
        self.assertEqual(result["zones"][0]["verdict"]["title"],"Lighting output held: direct Zigbee not admitted")

    def test_zone_route_uses_cache_only_and_asks_for_programming(self):
        gateway=StubGateway();panel=app.Panel(gateway,app.EventArchive(tempfile.mkdtemp()))
        panel.cache["devices"]=({"config_hash":7,"zones":[bridged(10000)]},app.time.monotonic())
        panel.cache["status"]=({"config_hash":7,"gateway_uptime_ms":100_000},app.time.monotonic())
        result=panel.zone_summaries({"available":True,"lights":[light("off")]},lambda tz:(at(14,28),"America/Los_Angeles"))
        self.assertEqual(gateway.calls,[])
        self.assertGreater(panel.programs_wanted_until,app.time.monotonic())
        self.assertEqual((result["home_assistant"],result["time_zone"]),(True,"America/Los_Angeles"))
        self.assertEqual(result["zones"][0]["verdict"]["tone"],"bad")
        self.assertIsNone(panel.zone_summaries({"available":False},lambda tz:(None,None))["zones"][0]["lutron"])

    def test_zone_route_ages_cached_readings_and_invalidates_stale_sources(self):
        panel=app.Panel(StubGateway(),app.EventArchive(tempfile.mkdtemp()))
        with patch.object(app.time,"monotonic",return_value=1000):
            panel.cache["devices"]=({"config_hash":7,"zones":[bridged(5000,at_ms=99_000)]},990)
            panel.cache["status"]=({"config_hash":7,"gateway_uptime_ms":100_000},990)
            result=panel.zone_summaries({"available":True,"lights":[light("on",128)]},lambda tz:(at(12),"UTC"))
            self.assertEqual(result["zones"][0]["lamp"]["age_ms"],11_000)
            self.assertEqual(result["zones"][0]["verdict"]["tone"],"wait")
            self.assertTrue(result["monitoring"]["delayed"])
            panel.cache["devices"]=({"config_hash":7,"zones":[bridged(5000)]},1000)
            panel.cache["status"]=({"config_hash":7,"gateway_uptime_ms":100_000},1000)
            panel.last_error="offline"
            delayed=panel.zone_summaries({"available":True,"lights":[light("on",128)]},lambda tz:(at(12),"UTC"))
            self.assertEqual(delayed["zones"][0]["verdict"]["tone"],"wait")
            self.assertTrue(delayed["monitoring"]["delayed"])
            panel.last_error=None
            panel.cache["status"]=({"config_hash":8,"gateway_uptime_ms":100_000},1000)
            mismatch=panel.zone_summaries({"available":True,"lights":[light("on",128)]},lambda tz:(at(12),"UTC"))
            self.assertEqual(mismatch["config_hash"],7)
            self.assertEqual(mismatch["zones"][0]["verdict"]["tone"],"wait")
            panel.cache["status"]=({"gateway_uptime_ms":100_000},1000)
            missing=panel.zone_summaries({"available":True,"lights":[light("on",128)]},lambda tz:(at(12),"UTC"))
            self.assertEqual(missing["zones"][0]["verdict"]["tone"],"wait")


if __name__=="__main__": unittest.main()
