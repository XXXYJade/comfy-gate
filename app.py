from flask import Flask, request, jsonify
import requests
import json
import base64
import copy
import time
import logging
import os
from dataclasses import dataclass
from pathlib import Path

# 自动获取脚本所在目录，解决相对路径问题
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WORKFLOWS_DIR = os.path.join(BASE_DIR, "workflows")

# -------------------------- 日志配置 --------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler(os.path.join(BASE_DIR, "gateway.log"), encoding="utf-8"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)
# ---------------------------------------------------------------

app = Flask(__name__)

COMFY_URL = "http://127.0.0.1:8188"
POLL_INTERVAL = 0.8
TIMEOUT = 120


# -------------------------- 数据模型 --------------------------
@dataclass
class ModelEntry:
    name: str            # 文件名去掉 .json
    path: str            # 来源文件绝对路径（仅用于日志）
    workflow: dict       # 节点字典（已解开 prompt 包装）
    prompt_node_id: str  # 正向提示词节点 ID
    save_node_id: str    # SaveImage 节点 ID


REGISTRY: dict[str, ModelEntry] = {}


# -------------------------- 工作流解析与节点识别 --------------------------
class ComfyHTTPError(Exception):
    """ComfyUI 返回了非 2xx 的 HTTP 响应"""


class ImageFetchError(Exception):
    """从 ComfyUI history 中取图片输出失败"""


def link_target(v, workflow) -> str | None:
    """连线格式 [node_id, output_slot]；返回 str 形式的 node_id 或 None"""
    if (isinstance(v, list) and len(v) == 2
            and isinstance(v[1], int) and str(v[0]) in workflow):
        return str(v[0])
    return None


def normalize_workflow(data) -> dict:
    """校验并规范化工作流 JSON：兼容裸节点字典与 {"prompt": {...}} 包装"""
    if not isinstance(data, dict):
        raise ValueError("顶层不是 JSON 对象")
    if isinstance(data.get("nodes"), list) or "links" in data:
        raise ValueError("看起来是画布保存格式，请用 导出（API）重新导出")
    if "prompt" in data and isinstance(data["prompt"], dict):
        data = data["prompt"]
    if not data:
        raise ValueError("不是 ComfyUI API 工作流格式")
    for node in data.values():
        if not isinstance(node, dict):
            raise ValueError("不是 ComfyUI API 工作流格式")
        if not isinstance(node.get("class_type"), str) or not isinstance(node.get("inputs"), dict):
            raise ValueError("不是 ComfyUI API 工作流格式")
    return data


def find_prompt_node(workflow: dict) -> str:
    """沿采样器 positive 连线向上追溯，找到唯一的正向提示词文本节点"""
    sampler_ids = []
    for nid, node in workflow.items():
        inputs = node["inputs"]
        cls = node["class_type"]
        if cls.startswith("KSampler") or (
            link_target(inputs.get("positive"), workflow) is not None
            and link_target(inputs.get("negative"), workflow) is not None
        ):
            sampler_ids.append(nid)

    candidates = set()
    for sampler_id in sampler_ids:
        target = link_target(workflow[sampler_id]["inputs"].get("positive"), workflow)
        if target is None:
            continue
        visited = set()
        stack = [target]
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            node = workflow[cur]
            text = node["inputs"].get("text")
            if isinstance(text, str):
                candidates.add(cur)
                continue
            for v in node["inputs"].values():
                t = link_target(v, workflow)
                if t is not None:
                    stack.append(t)

    ordered = sorted(candidates)
    if len(ordered) == 0:
        raise ValueError("提示词节点候选=0")
    if len(ordered) > 1:
        raise ValueError(f"提示词节点不唯一: {ordered}")
    return ordered[0]


def find_save_node(workflow: dict) -> str:
    """找到恰好一个 SaveImage 节点"""
    saves = [nid for nid, node in workflow.items() if node["class_type"] == "SaveImage"]
    if len(saves) != 1:
        raise ValueError(f"SaveImage 节点数量={len(saves)}（需恰好 1 个）")
    return saves[0]


def register_workflow(path: Path) -> None:
    """加载并注册单个工作流文件；任何异常都只跳过该文件并记录 WARNING"""
    name = path.stem
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw_text)
        workflow = normalize_workflow(data)
        prompt_node_id = find_prompt_node(workflow)
        save_node_id = find_save_node(workflow)
    except json.JSONDecodeError as e:
        logger.warning(f"跳过 {path.name}：JSON 解析失败: {e}")
        return
    except Exception as e:
        logger.warning(f"跳过 {path.name}：{e}")
        return

    try:
        REGISTRY[name] = ModelEntry(
            name=name,
            path=str(path.resolve()),
            workflow=workflow,
            prompt_node_id=prompt_node_id,
            save_node_id=save_node_id,
        )
        logger.info(
            f"已注册模型 {name}：prompt={prompt_node_id} save={save_node_id}（{path.name}）"
        )
    except Exception:
        logger.warning(f"跳过 {path.name}：注册失败", exc_info=True)


def build_registry() -> None:
    """启动时扫描 workflows/*.json，一次性构建只读注册表"""
    logger.info(f"开始扫描工作流目录：{WORKFLOWS_DIR}")
    if not os.path.isdir(WORKFLOWS_DIR):
        os.makedirs(WORKFLOWS_DIR, exist_ok=True)
        logger.warning(f"workflows 目录不存在，已自动创建：{WORKFLOWS_DIR}（当前 0 个模型）")

    files = sorted(
        (p for p in Path(WORKFLOWS_DIR).glob("*.json") if p.is_file()),
        key=lambda p: p.name.lower(),
    )
    for path in files:
        register_workflow(path)

    names = list(REGISTRY.keys())
    if names:
        logger.info(f"启动完成：共注册 {len(names)} 个模型：{', '.join(names)}")
    else:
        logger.warning(
            "启动完成：共注册 0 个模型；请把 ComfyUI 导出的 API JSON 放入 workflows/ 后重启"
        )
    logger.info("新增/修改工作流后需重启网关生效")


# -------------------------- ComfyUI 交互 --------------------------
def check_response(resp, action: str, log_body: bool = True) -> None:
    """把 ComfyUI 的非 2xx 响应转换为 ComfyHTTPError（按需记录响应正文）"""
    if resp.status_code >= 400:
        if log_body:
            try:
                body = resp.text[:4000]
            except Exception:
                body = "<读取响应正文失败>"
            logger.error(f"ComfyUI {action} 返回 HTTP {resp.status_code}，响应正文：{body}")
        else:
            logger.error(f"ComfyUI {action} 返回 HTTP {resp.status_code} {resp.reason}")
        raise ComfyHTTPError(f"HTTP {resp.status_code} {resp.reason}")


def get_image_base64(history_data, save_node_id):
    """从 comfy history 结果读取图片并转为 base64"""
    try:
        out = history_data["outputs"][save_node_id]["images"][0]
        img_url_params = {
            "filename": out["filename"],
            "subfolder": out["subfolder"],
            "type": out["type"],
        }
    except (KeyError, IndexError, TypeError) as e:
        logger.error(
            f"从 ComfyUI history 取图片信息失败 save_node_id={save_node_id}, "
            f"history={json.dumps(history_data, ensure_ascii=False)}",
            exc_info=True,
        )
        raise ImageFetchError("history 中缺少 SaveImage 输出") from e

    img_full_url = f"{COMFY_URL}/view"
    logger.debug(f"下载图片：{img_full_url} params={img_url_params}")
    img_resp = requests.get(img_full_url, params=img_url_params, timeout=30)
    check_response(img_resp, "GET /view", log_body=False)
    b64_data = base64.b64encode(img_resp.content).decode("utf-8")
    logger.info(f"图片base64编码完成，长度：{len(b64_data)}")
    return b64_data


# -------------------------- HTTP 路由 --------------------------
@app.route("/v1/models", methods=["GET"])
def list_models():
    return jsonify({
        "object": "list",
        "data": [{"id": name, "object": "model"} for name in REGISTRY],
    })


@app.route("/v1/images/generations", methods=["POST"])
def images_generations():
    t0 = time.time()
    try:
        raw_payload = request.get_json(silent=True)
        logger.info(f"收到生图请求，payload={json.dumps(raw_payload, ensure_ascii=False)}")

        if not isinstance(raw_payload, dict):
            logger.warning("请求体不是 JSON 对象")
            return jsonify({"error": "invalid json body"}), 400

        user_prompt = raw_payload.get("prompt")
        if not isinstance(user_prompt, str) or user_prompt == "":
            logger.warning("prompt为空或类型不是字符串")
            return jsonify({"error": "prompt is empty"}), 400

        req_model = raw_payload.get("model")
        entry = REGISTRY.get(req_model) if isinstance(req_model, str) else None
        if entry is None:
            logger.warning(f"未知model请求，model={req_model!r}")
            return jsonify({
                "error": f"unknown model: {req_model}",
                "available_models": list(REGISTRY.keys()),
            }), 400

        response_format = raw_payload.get("response_format", "b64_json")

        workflow = copy.deepcopy(entry.workflow)
        workflow[entry.prompt_node_id]["inputs"]["text"] = user_prompt
        logger.info(f"使用模型 {entry.name}（prompt节点={entry.prompt_node_id}）")

        # 提交 ComfyUI 任务
        submit_body = {"prompt": workflow, "client_id": "gateway-client"}
        submit_resp = requests.post(f"{COMFY_URL}/prompt", json=submit_body, timeout=20)
        check_response(submit_resp, "POST /prompt")
        try:
            submit_data = submit_resp.json()
        except ValueError:
            submit_data = None
        prompt_id = submit_data.get("prompt_id") if isinstance(submit_data, dict) else None
        if not prompt_id:
            logger.error(f"ComfyUI提交成功，但未返回prompt_id 完整响应={submit_resp.text}")
            return jsonify({"error": "comfy submit failed"}), 500
        logger.info(f"任务提交ComfyUI成功, prompt_id={prompt_id}")

        # 轮询 history
        start = time.time()
        result_b64 = None
        task_status = None
        while time.time() - start < TIMEOUT:
            hist_resp = requests.get(f"{COMFY_URL}/history/{prompt_id}", timeout=10)
            check_response(hist_resp, f"GET /history/{prompt_id}")
            hist = hist_resp.json()

            if prompt_id in hist:
                task_result = hist[prompt_id]
                status_info = task_result.get("status", {})
                task_status = status_info.get("status_str")
                logger.debug(f"轮询 {prompt_id} status_str={task_status}")

                if task_status == "success":
                    logger.info(f"ComfyUI任务成功 prompt_id={prompt_id}")
                    result_b64 = get_image_base64(task_result, entry.save_node_id)
                    break
                elif task_status == "error":
                    logger.error(
                        f"ComfyUI任务执行错误 prompt_id={prompt_id}, "
                        f"task_result={json.dumps(task_result, ensure_ascii=False)}"
                    )
                    return jsonify({"error": "comfy workflow error"}), 500
            time.sleep(POLL_INTERVAL)

        if result_b64 is None:
            elapsed = time.time() - start
            logger.error(f"任务超时 {prompt_id} 已等待 {elapsed:.2f}s last_status={task_status}")
            return jsonify({"error": "timeout"}), 504

        total_cost = time.time() - t0
        logger.info(f"接口全部完成，总耗时 {total_cost:.2f}s")

        # 本地网关无公网图床，收到 url 参数依然返回 b64_json 并打印警告
        if response_format == "url":
            logger.warning("收到response_format=url，本地网关不支持url，强制返回b64_json")

        return jsonify({
            "created": int(time.time()),
            "data": [{"b64_json": result_b64}],
        })

    except ComfyHTTPError as e:
        return jsonify({"error": f"comfy network error: {e}"}), 502
    except ImageFetchError as e:
        return jsonify({"error": f"comfy image fetch failed: {e}"}), 502
    except requests.exceptions.RequestException as re:
        logger.error("网络请求异常 ComfyUI连接失败", exc_info=True)
        return jsonify({"error": f"comfy network error: {str(re)}"}), 502
    except Exception as e:
        logger.error("网关内部未知异常", exc_info=True)
        return jsonify({"error": f"gateway internal error: {str(e)}"}), 500


if __name__ == "__main__":
    build_registry()
    logger.info("Gateway 启动，监听 0.0.0.0:8000")
    app.run(host="0.0.0.0", port=8000, debug=False)