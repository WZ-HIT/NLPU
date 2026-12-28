"""HTTP API and Web UI server for the Experiment Goal-Tree Tracker."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .rewriter import (
    decompose_and_rewrite_markdown,
    inspect_providers_status,
    rewrite_experiment_card,
    synthesize_node_summary,
)
from .scanner import (
    adopt_inbox_item,
    adopt_inbox_items_batch,
    ignore_inbox_item,
    ignore_inbox_items_batch,
    scan_latest_progress,
)
from .schema import (
    normalize_experiment,
    normalize_node,
    normalize_rq,
    slugify_id,
)
from .seed_data import ensure_seeded
from .storage import TrackerStorage, read_safe_artifact
from .web_ui import build_standalone_html, render_web_ui


def export_project_standalone_html(storage: TrackerStorage, project_id: str) -> str:
    summaries = storage.list_projects()
    all_projects = {s["project_id"]: storage.load_project(s["project_id"]) for s in summaries}
    if project_id not in all_projects:
        raise FileNotFoundError(f"未知课题 ID: {project_id}")
    return build_standalone_html(
        primary_project=all_projects[project_id],
        all_projects=all_projects,
        project_summaries=summaries,
        glossary=storage.load_glossary(),
    )


def create_http_handler(storage: TrackerStorage) -> type[BaseHTTPRequestHandler]:
    write_lock = threading.RLock()

    class ExpTrackerHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep server stdout concise and clean
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path == "/":
                    self._send_bytes(200, "text/html; charset=utf-8", render_web_ui().encode("utf-8"))
                    return

                if path == "/api/health":
                    self._send_json(
                        {
                            "status": "ok",
                            "data_dir": str(storage.root),
                            "projects": storage.list_projects(),
                        }
                    )
                    return

                if path == "/api/bootstrap":
                    summaries = storage.list_projects()
                    if not summaries:
                        ensure_seeded(storage)
                        summaries = storage.list_projects()
                    req_pid = (qs.get("project_id") or [""])[0].strip()
                    chosen_pid = (
                        req_pid
                        if any(p["project_id"] == req_pid for p in summaries)
                        else summaries[0]["project_id"]
                    )
                    self._send_json(
                        {
                            "projects": summaries,
                            "project": storage.load_project(chosen_pid),
                            "glossary": storage.load_glossary(),
                            "inbox": storage.load_inbox(),
                            "providers_status": inspect_providers_status(storage.load_settings()),
                        }
                    )
                    return

                if path == "/api/glossary":
                    self._send_json({"terms": storage.load_glossary()})
                    return

                if path == "/api/providers":
                    self._send_json(inspect_providers_status(storage.load_settings()))
                    return

                if path == "/api/artifact":
                    target_path = (qs.get("path") or [""])[0].strip()
                    if not target_path:
                        self._send_json({"error": "缺少 path 参数"}, status=400)
                        return
                    preview = read_safe_artifact(target_path)
                    self._send_json(preview)
                    return

                if path == "/api/export-html":
                    summaries = storage.list_projects()
                    req_pid = (qs.get("project_id") or [""])[0].strip() or summaries[0]["project_id"]
                    html_doc = export_project_standalone_html(storage, req_pid)
                    body = html_doc.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header(
                        "Content-Disposition",
                        f'attachment; filename="{req_pid}-goal-tree.html"',
                    )
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self._send_json({"error": f"未知接口: {path}"}, status=404)
            except PermissionError as exc:
                self._send_json({"error": str(exc)}, status=403)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, status=404)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                with write_lock:
                    if path == "/api/projects":
                        pid = str(body.get("project_id") or "").strip()
                        title = str(body.get("title") or "").strip()
                        hyp = str(body.get("hypothesis") or "").strip()
                        if storage.project_path(pid).exists():
                            self._send_json({"error": f"课题 {pid} 已存在"}, status=409)
                            return
                        new_proj = storage.save_project(
                            {
                                "project_id": pid,
                                "title": title,
                                "subtitle": "",
                                "nodes": [
                                    {
                                        "id": f"root-{pid}",
                                        "parent_id": None,
                                        "order": 0,
                                        "code": "G0",
                                        "title": title,
                                        "status": "active",
                                        "hypothesis": hyp,
                                        "summary": {"raw": hyp, "plain": hyp},
                                        "rqs": [],
                                    }
                                ],
                                "experiments": [],
                            },
                            reason="create-project",
                        )
                        self._send_json({"project": new_proj}, status=201)
                        return

                    m_nodes = re.fullmatch(r"/api/projects/([A-Za-z0-9._-]+)/nodes", path)
                    if m_nodes:
                        pid = unquote(m_nodes.group(1))
                        proj = storage.load_project(pid)
                        node_obj = normalize_node(body, default_order=len(proj["nodes"]))
                        existing_idx = next(
                            (i for i, n in enumerate(proj["nodes"]) if n["id"] == node_obj["id"]),
                            None,
                        )
                        if existing_idx is not None:
                            node_obj["order"] = proj["nodes"][existing_idx]["order"]
                            proj["nodes"][existing_idx] = node_obj
                        else:
                            existing_ids = {n["id"] for n in proj["nodes"]}
                            if node_obj["id"] in existing_ids:
                                node_obj["id"] = slugify_id("node", node_obj["title"])
                            proj["nodes"].append(node_obj)
                        saved = storage.save_project(proj, reason=f"upsert-node-{node_obj['id']}")
                        self._send_json({"node": node_obj, "project": saved})
                        return

                    m_rqs = re.fullmatch(r"/api/projects/([A-Za-z0-9._-]+)/rqs", path)
                    if m_rqs:
                        pid = unquote(m_rqs.group(1))
                        proj = storage.load_project(pid)
                        target_nid = str(body.get("node_id") or "").strip()
                        node = next((n for n in proj["nodes"] if n["id"] == target_nid), None)
                        if not node:
                            self._send_json({"error": f"未知节点 {target_nid}"}, status=404)
                            return
                        rq_obj = normalize_rq(body, default_node_id=target_nid)
                        idx = next((i for i, r in enumerate(node["rqs"]) if r["id"] == rq_obj["id"]), None)
                        if idx is not None:
                            node["rqs"][idx] = rq_obj
                        else:
                            node["rqs"].append(rq_obj)
                        saved = storage.save_project(proj, reason=f"upsert-rq-{rq_obj['id']}")
                        self._send_json({"rq": rq_obj, "project": saved})
                        return

                    m_exps = re.fullmatch(r"/api/projects/([A-Za-z0-9._-]+)/experiments", path)
                    if m_exps:
                        pid = unquote(m_exps.group(1))
                        proj = storage.load_project(pid)
                        exp_obj = normalize_experiment(body, default_order=len(proj["experiments"]))
                        idx = next(
                            (i for i, e in enumerate(proj["experiments"]) if e["id"] == exp_obj["id"]),
                            None,
                        )
                        if idx is not None and body.get("id"):
                            exp_obj["order"] = proj["experiments"][idx]["order"]
                            proj["experiments"][idx] = exp_obj
                        else:
                            existing_ids = {e["id"] for e in proj["experiments"]}
                            base_id = exp_obj["id"]
                            n_try = 2
                            while exp_obj["id"] in existing_ids:
                                exp_obj["id"] = f"{base_id}-{n_try}"
                                n_try += 1
                            proj["experiments"].append(exp_obj)
                        saved = storage.save_project(proj, reason=f"upsert-exp-{exp_obj['id']}")
                        self._send_json({"experiment": exp_obj, "project": saved})
                        return

                    if path == "/api/scan":
                        pid = str(body.get("project_id") or "nlpu-localization").strip()
                        result = scan_latest_progress(storage, project_id=pid)
                        self._send_json(result)
                        return

                    if path == "/api/inbox/adopt":
                        card = adopt_inbox_item(
                            storage,
                            project_id=str(body.get("project_id") or "nlpu-localization"),
                            inbox_item_id=str(body.get("inbox_item_id") or ""),
                            target_node_id=body.get("target_node_id"),
                        )
                        self._send_json({"experiment": card})
                        return

                    if path == "/api/inbox/adopt-batch":
                        items_spec = body.get("items")
                        batch_res = adopt_inbox_items_batch(
                            storage,
                            project_id=str(body.get("project_id") or "nlpu-localization"),
                            items_spec=items_spec if isinstance(items_spec, list) else None,
                        )
                        self._send_json(batch_res)
                        return

                    if path == "/api/inbox/ignore":
                        ignored = ignore_inbox_item(
                            storage,
                            inbox_item_id=str(body.get("inbox_item_id") or ""),
                        )
                        self._send_json({"item": ignored})
                        return

                    if path == "/api/inbox/ignore-batch":
                        ids = body.get("inbox_item_ids") or []
                        res = ignore_inbox_items_batch(
                            storage,
                            inbox_item_ids=[str(x) for x in ids] if isinstance(ids, list) else [],
                        )
                        self._send_json(res)
                        return

                    if path == "/api/rewrite/experiment":
                        updated = rewrite_experiment_card(
                            storage,
                            project_id=str(body.get("project_id") or "nlpu-localization"),
                            exp_id=str(body.get("exp_id") or ""),
                            provider_key=body.get("provider_key"),
                            runtime_api_key=body.get("runtime_api_key"),
                            custom_instruction=str(body.get("custom_instruction") or ""),
                        )
                        self._send_json({"experiment": updated})
                        return

                    if path == "/api/rewrite/node-summary":
                        updated_node = synthesize_node_summary(
                            storage,
                            project_id=str(body.get("project_id") or "nlpu-localization"),
                            node_id=str(body.get("node_id") or ""),
                            provider_key=body.get("provider_key"),
                            runtime_api_key=body.get("runtime_api_key"),
                            custom_instruction=str(body.get("custom_instruction") or ""),
                        )
                        self._send_json({"node": updated_node})
                        return

                    if path == "/api/rewrite/decompose":
                        draft = decompose_and_rewrite_markdown(
                            storage,
                            project_id=str(body.get("project_id") or "nlpu-localization"),
                            markdown_text=str(body.get("markdown_text") or ""),
                            source_label=str(body.get("source_label") or ""),
                            provider_key=body.get("provider_key"),
                            runtime_api_key=body.get("runtime_api_key"),
                            custom_instruction=str(body.get("custom_instruction") or ""),
                        )
                        self._send_json({"draft": draft})
                        return

                    self._send_json({"error": f"未知 POST 接口: {path}"}, status=404)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, status=404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, status=500)

        def do_PUT(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                with write_lock:
                    if path == "/api/glossary":
                        saved_terms = storage.save_glossary(body.get("terms") or [])
                        self._send_json({"terms": saved_terms})
                        return

                    if path == "/api/providers":
                        updated = storage.save_settings(body)
                        self._send_json(inspect_providers_status(updated))
                        return

                    self._send_json({"error": f"未知 PUT 接口: {path}"}, status=404)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, status=500)

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                with write_lock:
                    m_del_node = re.fullmatch(r"/api/projects/([A-Za-z0-9._-]+)/nodes/([A-Za-z0-9._-]+)", path)
                    if m_del_node:
                        pid, nid = unquote(m_del_node.group(1)), unquote(m_del_node.group(2))
                        proj = storage.load_project(pid)
                        if any(n.get("parent_id") == nid for n in proj["nodes"]):
                            self._send_json({"error": "请先删除或移动该节点下的子分目标。"}, status=400)
                            return
                        if any(e.get("node_id") == nid for e in proj["experiments"]):
                            self._send_json({"error": "请先删除或转移该节点下挂载的实验卡。"}, status=400)
                            return
                        proj["nodes"] = [n for n in proj["nodes"] if n["id"] != nid]
                        saved = storage.save_project(proj, reason=f"delete-node-{nid}")
                        self._send_json({"project": saved})
                        return

                    m_del_exp = re.fullmatch(r"/api/projects/([A-Za-z0-9._-]+)/experiments/([A-Za-z0-9._-]+)", path)
                    if m_del_exp:
                        pid, eid = unquote(m_del_exp.group(1)), unquote(m_del_exp.group(2))
                        proj = storage.load_project(pid)
                        proj["experiments"] = [e for e in proj["experiments"] if e["id"] != eid]
                        for e in proj["experiments"]:
                            e["relations"] = [r for r in (e.get("relations") or []) if r.get("target_exp_id") != eid]
                        saved = storage.save_project(proj, reason=f"delete-exp-{eid}")
                        self._send_json({"project": saved})
                        return

                    self._send_json({"error": f"未知 DELETE 接口: {path}"}, status=404)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, status=500)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object.")
            return parsed

        def _send_json(self, payload: Any, *, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return ExpTrackerHandler


def run_server(
    storage: TrackerStorage,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> None:
    ensure_seeded(storage)
    server = ThreadingHTTPServer((host, port), create_http_handler(storage))
    actual_host, actual_port = server.server_address[:2]
    print(f"[NLPU Experiment Console] 数据目录: {storage.root}")
    print(f"[NLPU Experiment Console] 访问地址: http://{actual_host}:{actual_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[NLPU Experiment Console] 服务已停止。")
    finally:
        server.server_close()
