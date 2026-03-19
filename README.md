# auth2api

`auth2api` 是一个把大量 `auth.json` 组织成 token 池、自动轮换并对外暴露成 OpenAI 风格接口的服务。

当前实现包含：
- `POST /v1/chat/completions`
- `POST /v1/responses`
- `WS /responses`
- `GET /v1/models`
- `GET /healthz`
- `POST /admin/sync`
- `GET /admin/tokens`
- `POST /admin/tokens/{id}/enable`

## 工作方式

- 从仓库根目录下的 `tokens/*.json` 导入认证数据到 SQLite
- 请求进入后，从 token 池里选择一个可用 token
- 对 `401/403/429/5xx`、网络错误、额度错误做冷却或熔断
- 通过 `reconciler` 定时恢复冷却结束的 token
- 对外提供 OpenAI 风格 HTTP 接口，内部通过 Codex websocket 上游提供服务

## 目录

- `codexapi/`：应用代码
- `data/`：SQLite 数据库目录，默认不会提交
- `tokens/`：待导入的 `auth.json` 文件目录，默认不会提交

## 环境

建议 Python `3.12`。

安装依赖：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 启动

```bash
mkdir -p data tokens
python -m codexapi.sync_tokens
uvicorn codexapi.app:app --host 0.0.0.0 --port 13467
```

## 关键环境变量

```bash
export CODEXAPI_DB_PATH="$PWD/data/codexapi.db"
export CODEXAPI_TOKENS_DIR="$PWD/tokens"
export CODEXAPI_UPSTREAM_BASE_URL='https://api.openai.com'
export CODEXAPI_UPSTREAM_WS_URL='wss://chatgpt.com/backend-api/codex/responses'
export CODEXAPI_HTTP_PROXY='http://127.0.0.1:1081'
export CODEXAPI_WS_PROXY='http://127.0.0.1:1081'
export CODEXAPI_PASSWORD='sk-your-secret'
export CODEXAPI_REQUEST_TIMEOUT='120'
export CODEXAPI_MAX_ATTEMPTS='5'
```

## OpenAI 兼容调用

```bash
curl http://127.0.0.1:13467/v1/chat/completions \
  -H 'Authorization: Bearer sk-your-secret' \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "gpt-5.4",
    "reasoning_effort": "medium",
    "messages": [
      {"role": "user", "content": "Reply with exactly OK"}
    ]
  }'
```

流式：

```bash
curl -N http://127.0.0.1:13467/v1/chat/completions \
  -H 'Authorization: Bearer sk-your-secret' \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "gpt-5.4",
    "stream": true,
    "reasoning_effort": "medium",
    "messages": [
      {"role": "user", "content": "Reply with exactly OK"}
    ]
  }'
```

## systemd

```bash
mkdir -p ~/.config/codexapi
cp codexapi/systemd/codexapi.env.example ~/.config/codexapi/codexapi.env

mkdir -p ~/.config/systemd/user
cp codexapi/systemd/codexapi.service ~/.config/systemd/user/
cp codexapi/systemd/codexapi-reconciler.service ~/.config/systemd/user/
cp codexapi/systemd/codexapi-reconciler.timer ~/.config/systemd/user/

systemctl --user daemon-reload
systemctl --user enable --now codexapi.service
systemctl --user enable --now codexapi-reconciler.timer
```
