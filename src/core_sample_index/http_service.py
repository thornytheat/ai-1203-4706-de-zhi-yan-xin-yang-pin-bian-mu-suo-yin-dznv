"""纯标准库诊断与编目检索 HTTP 服务（ThreadingHTTPServer）。"""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from core_sample_index.catalog_orchestrator import CoreCatalogOrchestrator
from core_sample_index.depth_interval_search import DepthIntervalQuery
from core_sample_index.errata_revert_ctl import ErrataRevertCommand

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "服务健康探针与当前生效世代摘要"},
    {"method": "GET", "path": "/routes", "summary": "列出全部诊断与编目检索接口路由"},
    {"method": "GET", "path": "/api/epochs", "summary": "查询全部倒排世代及当前生效世代"},
    {"method": "GET", "path": "/api/lineage", "summary": "查询谱系日志列表与快照完整性汇总"},
    {"method": "POST", "path": "/api/ingest", "summary": "清洗岩芯批次记录、乐观锁落库并发布新世代"},
    {"method": "POST", "path": "/api/search", "summary": "执行半开孔深区间与岩性检索重排并记谱系"},
    {"method": "POST", "path": "/api/revert", "summary": "执行勘误撤回与世代原子回滚并签发新世代（同单号重试幂等）"},
    {"method": "POST", "path": "/api/errata/submit", "summary": "勘误入口联合提交：增量入库与勘误撤回同时生效，重试返回首次结果"},
    {"method": "POST", "path": "/api/errata/supplements", "summary": "同号补测件到库登记，证据入台账并发布可检索证据记录"},
    {"method": "POST", "path": "/api/errata/adjudicate", "summary": "依据补测材料裁定是否复录并绑定原号到复录记录"},
    {"method": "GET", "path": "/api/errata/cases", "summary": "查询勘误单案件、裁定与原号绑定列表"},
    {"method": "GET", "path": "/api/errata/trace", "summary": "沿原号追溯旧样、补测来件、撤回、裁定与绑定链条"},
    {"method": "GET", "path": "/api/errata/supplements", "summary": "按原号或勘误单查询同号补测件"},
]


def _parse_query_payload(item: dict[str, Any], default_idx: int) -> DepthIntervalQuery:
    return DepthIntervalQuery(
        query_id=str(item.get("query_id") or f"Q-{default_idx:03d}"),
        query_text=str(item.get("query_text") or item.get("query") or ""),
        borehole_id=str(item["borehole_id"]) if item.get("borehole_id") else None,
        top_m=float(item["top_m"]) if item.get("top_m") is not None else None,
        bottom_m=float(item["bottom_m"]) if item.get("bottom_m") is not None else None,
        required_minerals=tuple(str(val) for val in item.get("required_minerals", ())),
        top_k=int(item.get("top_k", 10)),
    )


class CoreIndexHTTPServer(ThreadingHTTPServer):
    """持有编排器实例的多线程标准库 HTTP 服务器。"""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        orchestrator: CoreCatalogOrchestrator,
    ) -> None:
        self.orchestrator = orchestrator
        super().__init__(server_address, CoreIndexRequestHandler)


class CoreIndexRequestHandler(BaseHTTPRequestHandler):
    """处理岩芯编目检索服务的 GET/POST JSON 请求。"""

    server: CoreIndexHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        content_len = int(raw_len) if raw_len and raw_len.isdigit() else 0
        if content_len <= 0:
            return {}
        raw_bytes = self.rfile.read(content_len)
        decoded = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("JSON_BODY_MUST_BE_OBJECT")
        return decoded

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        params = parse_qs(parsed.query)
        orch = self.server.orchestrator

        try:
            if route == "/healthz":
                self._send_json(HTTPStatus.OK, orch.health_status())
                return
            if route == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
                return
            if route == "/api/epochs":
                live = orch.postings.get_live_epoch()
                epochs = [rec.as_dict() for rec in orch.postings.list_epochs()]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "live_epoch_id": live.epoch_id if live is not None else 0,
                        "epochs": epochs,
                    },
                )
                return
            if route == "/api/lineage":
                limit = int(params.get("limit", ["25"])[0])
                kind = params.get("kind", [None])[0]
                events = [entry.as_dict() for entry in orch.lineage.list_events(event_kind=kind, limit=limit)]
                ledger = orch.lineage.build_lineage_ledger().as_dict()
                self._send_json(HTTPStatus.OK, {"ledger": ledger, "events": events})
                return
            if route == "/api/errata/cases":
                errata_id = params.get("errata_id", [None])[0]
                self._send_json(HTTPStatus.OK, orch.list_errata_cases(errata_id=errata_id))
                return
            if route == "/api/errata/trace":
                original_id = params.get("original_sample_id", params.get("original_no", [""]))[0]
                if not original_id:
                    raise ValueError("ORIGINAL_SAMPLE_ID_REQUIRED")
                self._send_json(HTTPStatus.OK, orch.trace_original_number(original_id))
                return
            if route in {"/api/errata/supplements", "/api/supplements"}:
                original_id = params.get("original_sample_id", params.get("original_no", [None]))[0]
                errata_id = params.get("errata_id", [None])[0]
                self._send_json(
                    HTTPStatus.OK,
                    orch.list_supplemental_materials(
                        original_sample_id=original_id,
                        errata_id=errata_id,
                    ),
                )
                return
            if route.startswith("/api/errata/numbers/"):
                original_id = route[len("/api/errata/numbers/") :].strip("/")
                self._send_json(HTTPStatus.OK, orch.trace_original_number(original_id))
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"ROUTE_NOT_FOUND:{route}"})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        orch = self.server.orchestrator

        try:
            body = self._read_json_body()
            if route == "/api/ingest":
                records = body.get("records", [])
                if not isinstance(records, list):
                    raise ValueError("RECORDS_MUST_BE_LIST")
                expected_raw = body.get("expected_versions")
                expected_versions = (
                    {str(k): int(v) for k, v in expected_raw.items()}
                    if isinstance(expected_raw, dict)
                    else None
                )
                note = str(body.get("summary_note") or "http_ingest")
                result = orch.ingest_records(records, expected_versions=expected_versions, summary_note=note)
                self._send_json(HTTPStatus.OK, result)
                return

            if route == "/api/search":
                epoch_raw = body.get("epoch_id")
                epoch_id = int(epoch_raw) if epoch_raw is not None else None
                if isinstance(body.get("queries"), list):
                    queries = [
                        _parse_query_payload(item, idx)
                        for idx, item in enumerate(body["queries"], start=1)
                    ]
                    result = orch.search_batch(queries, epoch_id=epoch_id, batch_label="http_batch")
                else:
                    query = _parse_query_payload(body, 1)
                    profile_override = body.get("profile_override")
                    result = orch.search_single(
                        query,
                        epoch_id=epoch_id,
                        profile_override=profile_override if isinstance(profile_override, dict) else None,
                    )
                self._send_json(HTTPStatus.OK, result)
                return

            if route == "/api/revert":
                retracted_raw = body.get("retracted_sample_ids", [])
                if not isinstance(retracted_raw, list):
                    raise ValueError("RETRACTED_SAMPLE_IDS_MUST_BE_LIST")
                cmd = ErrataRevertCommand(
                    errata_id=str(body.get("errata_id") or ""),
                    engineer=str(body.get("engineer") or "geology_engineer"),
                    reason=str(body.get("reason") or ""),
                    retracted_sample_ids=tuple(str(sid) for sid in retracted_raw),
                    target_epoch=int(body.get("target_epoch", 1)),
                )
                result = orch.revert_errata(cmd)
                self._send_json(HTTPStatus.OK, result)
                return

            if route in {"/api/errata/submit", "/api/errata/submission"}:
                result = orch.submit_errata_entry(body)
                self._send_json(HTTPStatus.OK, result)
                return

            if route in {
                "/api/errata/supplements",
                "/api/errata/supplement",
                "/api/errata/retest",
                "/api/supplements",
                "/api/supplement",
            }:
                materials = body.get("materials", body.get("records", body if body else []))
                if isinstance(materials, Mapping):
                    materials = [materials]
                if not isinstance(materials, list):
                    raise ValueError("SUPPLEMENTAL_MATERIALS_MUST_BE_LIST")
                result = orch.receive_supplement_materials(materials)
                self._send_json(HTTPStatus.OK, result)
                return

            if route in {
                "/api/errata/adjudicate",
                "/api/errata/decision",
                "/api/errata/rerecord",
                "/api/rerecord",
                "/api/adjudicate",
            }:
                result = orch.adjudicate_errata(body)
                self._send_json(HTTPStatus.OK, result)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"ROUTE_NOT_FOUND:{route}"})
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def run_http_server(
    orchestrator: CoreCatalogOrchestrator,
    bind: str = "0.0.0.0",
    port: int = 8000,
) -> None:
    """启动阻塞式多线程 HTTP 诊断与检索服务。"""
    httpd = CoreIndexHTTPServer((bind, int(port)), orchestrator)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
