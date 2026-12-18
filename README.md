# ComfyGate

本地 ComfyUI 多模型网关：把 ComfyUI「导出（API）」工作流自动注册为 OpenAI 兼容的图片生成模型。

- `POST /v1/images/generations`：按 `model` 路由到 `workflows/<模型名>.json`，返回 `b64_json`
- `GET /v1/models`：列出所有已注册模型
- 新增/切换模型：导出 API JSON 放进 `workflows/`，重启网关即可，无需改代码

## 目录结构

```
Comfy Gate/
├─ app.py                # 网关实现（单文件）
├─ gateway_start.bat     # Windows 启动脚本
├─ requirements.txt      # 依赖：Flask + requests
├─ workflows/            # 工作流目录：文件名（去 .json）= 模型名
├─ tests/                # 单元测试
└─ docs/                 # PRD 与设计文档
```

## 快速开始

1. 安装依赖（Python 3.12）：

   ```cmd
   python -m pip install -r requirements.txt
   ```

2. 启动 ComfyUI（默认监听 `http://127.0.0.1:8188`）。

3. 在 ComfyUI 画布中选择「导出工作流（API）」，保存为 `workflows/<模型名>.json`。
   例如 `workflows/flux3-klein.json`，模型名就是 `flux3-klein`。

4. 启动网关：

   - 双击 `gateway_start.bat`；或
   - 命令行执行 `python app.py`。

   启动日志会打印每个模型的识别结果，例如：

   ```
   已注册模型 flux3-klein：prompt=29 save=9（flux3-klein.json）
   启动完成：共注册 1 个模型：flux3-klein
   ```

5. 调用：

   ```cmd
   curl http://127.0.0.1:8000/v1/models

   curl -X POST http://127.0.0.1:8000/v1/images/generations -H "Content-Type: application/json" -d "{\"model\":\"flux3-klein\",\"prompt\":\"a cute cat\"}"
   ```

   > CMD 下 curl 命令保持单行，不要用 `\` 或 `^` 换行。

## 工作流自动识别

- 支持裸节点字典和 `{"prompt": {...}}` 包装；画布保存格式会被跳过，请重新「导出（API）」。
- 采样器：`class_type` 以 `KSampler` 开头，或 `inputs` 同时含 `positive`/`negative` 连线。
- 提示词节点：从采样器 `positive` 连线向上追溯，遇到 `inputs.text` 为字符串的节点即候选；候选必须唯一。
- 保存节点：`class_type == "SaveImage"`，必须恰好 1 个。
- 无法识别或不合法的 JSON 只在日志中记录 WARNING 并跳过，不影响其它模型。

## 说明与限制

- 网关监听 `0.0.0.0:8000`，日志写入 `gateway.log`。
- 请求参数 `size` / `n` / `seed` 等本期不做映射，工作流文件里的值就是最终值。
- `response_format` 传 `url` 仍返回 `b64_json`，并写一条 WARNING。
- 一次请求只返回第一张图（`images[0]`）。
- 新增/修改工作流需重启网关；不支持热重载。

## 测试

```cmd
python -m unittest discover -s tests -v
```