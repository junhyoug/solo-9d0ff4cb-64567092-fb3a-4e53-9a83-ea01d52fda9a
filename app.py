"""Flask front end for the local Kubernetes Indexed Job drill page."""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from simulator import (
    ActionResult,
    NotFoundError,
    Simulator,
    SimulatorError,
    ValidationError,
)

def _env_total() -> int:
    raw = os.environ.get("DRILL_TOTAL", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return 6
    return value if 0 <= value <= 100 else 6


app = Flask(__name__)
app.json.ensure_ascii = False

simulator = Simulator(total=_env_total())


def _payload() -> dict:
    data = request.get_json(silent=True)
    if data is None and request.form:
        data = request.form.to_dict()
    return data if isinstance(data, dict) else {}


def _coerce_total(raw) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValidationError("切片总数必须是整数。")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        if not raw.is_integer():
            raise ValidationError("切片总数必须是整数。")
        return int(raw)
    text = str(raw).strip()
    try:
        return int(text)
    except ValueError as exc:
        raise ValidationError(f"切片总数必须是整数，收到的是 {raw!r}。") from exc


def _required(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"缺少参数 {key}。")
    return value.strip()


def _respond(action: ActionResult):
    status = 200 if action.ok else 409
    return jsonify(
        {
            "ok": action.ok,
            "kind": action.kind,
            "message": action.message,
            "state": simulator.snapshot(),
        }
    ), status


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/state")
def state():
    return jsonify(simulator.snapshot())


@app.post("/api/reset")
def reset():
    data = _payload()
    total = _coerce_total(data.get("total"))
    return _respond(simulator.reset(total))


@app.post("/api/total")
def set_total():
    data = _payload()
    total = _coerce_total(data.get("total"))
    if total is None:
        raise ValidationError("请填写新的切片总数。")
    return _respond(simulator.set_total(total))


@app.post("/api/pods/<path:pod_id>/deliver")
def deliver(pod_id: str):
    data = _payload()
    name = data.get("name")
    if name is not None and not isinstance(name, str):
        raise ValidationError("成果文件名必须是字符串。")
    return _respond(simulator.deliver(pod_id, name))


@app.post("/api/pods/<path:pod_id>/exit")
def request_exit(pod_id: str):
    return _respond(simulator.request_exit(pod_id))


@app.post("/api/pods/<path:pod_id>/fail")
def report_failure(pod_id: str):
    return _respond(simulator.report_failure(pod_id))


@app.post("/api/pods/<path:pod_id>/finish-exit")
def finish_exit(pod_id: str):
    return _respond(simulator.finish_exit(pod_id))


@app.errorhandler(ValidationError)
def handle_validation(exc: ValidationError):
    return jsonify({"ok": False, "kind": "error", "message": str(exc)}), 400


@app.errorhandler(NotFoundError)
def handle_not_found(exc: NotFoundError):
    return jsonify({"ok": False, "kind": "error", "message": str(exc)}), 404


@app.errorhandler(SimulatorError)
def handle_simulator_error(exc: SimulatorError):
    return jsonify({"ok": False, "kind": "error", "message": str(exc)}), 400


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
