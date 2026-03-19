# codexapi

第一版目标：

- 读取项目根目录 `tokens/*.json`
- 把 `auth.json` 元数据导入 SQLite
- 对外暴露一个单一 API 地址
- 内部根据请求结果自动轮换 token

## 当前实现

- 外部接口：
  - `POST/GET/... /v1/{path}`，转发到上游 `https://api.openai.com/v1/{path}`
  - `GET /models` 和 `GET /v1/models`，从本机 `~/.codex/models_cache.json` 返回模型列表
  - `WS /responses`，转发到上游 `wss://chatgpt.com/backend-api/codex/responses`
- 认证来源：每个 token 文件里的 `tokens.access_token`
- 轮换策略：
  - 优先使用 `healthy` token
  - 遇到 `500/502/503/504` 或网络错误，进入短冷却
  - 遇到额度、scope、rate limit 一类错误，进入长冷却
  - 遇到认证/工作区明显失效，标记为 `broken`
  - 冷却结束后会被 `reconciler` 自动放回池子
- 管理接口：
  - `GET /healthz`
  - `POST /admin/sync`
  - `GET /admin/tokens`
  - `POST /admin/tokens/{id}/enable`

## 限制

这批 `auth.json` 里的 `access_token` 目前并不具备完整官方 OpenAI API scope。

已实测：

- `GET /v1/models` 返回缺少 `api.model.read`
- `POST /v1/responses` 返回缺少 `api.responses.write`

所以这版服务已经能做“token 池 + 轮换代理 + 可用性打分”，但是否能真正调用成功，仍取决于具体上游接口和 token scope。

换句话说：

- 架构已经搭对了
- 真正可用的上游路径，还需要继续针对这批 token 做适配

## 启动

```bash
source ~/miniconda3/etc/profile.d/conda.sh
conda activate codexapi

python -m codexapi.sync_tokens
uvicorn codexapi.app:app --host 0.0.0.0 --port 8080
```

说明：

- 服务会继承当前 shell 的代理环境变量
- 你在 `~/.zshrc` 里配置的 `http_proxy=https_proxy=127.0.0.1:1081`、`all_proxy=socks5://127.0.0.1:1080` 会自动生效
- 如果需要，先执行 `proxy_on`

## 可选环境变量

```bash
export CODEXAPI_PASSWORD='your-secret'
export CODEXAPI_DB_PATH="$PWD/data/codexapi.db"
export CODEXAPI_TOKENS_DIR="$PWD/tokens"
export CODEXAPI_UPSTREAM_BASE_URL='https://api.openai.com'
export CODEXAPI_UPSTREAM_WS_URL='wss://chatgpt.com/backend-api/codex/responses'
export CODEXAPI_HTTP_PROXY='http://127.0.0.1:1081'
export CODEXAPI_WS_PROXY='http://127.0.0.1:1081'
export CODEXAPI_REQUEST_TIMEOUT='120'
export CODEXAPI_MAX_ATTEMPTS='5'
```

开启密码后：

- 管理接口需要 `Authorization: Bearer <password>` 或 `X-CodexAPI-Key: <password>`
- 代理接口也需要同样的密码

## 已验证的 Codex CLI 用法

这个命令已经实测跑通：

```bash
source ~/miniconda3/etc/profile.d/conda.sh
conda activate codexapi
cd ~/projs/my_group_ai

uvicorn codexapi.app:app --host 127.0.0.1 --port 8081
```

另开一个终端：

```bash
cd ~/projs/my_group_ai
codex exec \
  --skip-git-repo-check \
  --color never \
  -c 'openai_base_url="http://127.0.0.1:8081"' \
  'Reply with exactly OK'
```

目前本地服务已验证：

- 能接住 `codex` 发来的 `WS /responses`
- 能从 token 池中取一个 `auth.json`
- 能代理到 `wss://chatgpt.com/backend-api/codex/responses`
- `codex exec` 能正常返回结果

## systemd

把环境文件放到：

```bash
mkdir -p ~/.config/codexapi
cp codexapi/systemd/codexapi.env.example ~/.config/codexapi/codexapi.env
```

安装用户级 unit：

```bash
mkdir -p ~/.config/systemd/user
cp codexapi/systemd/codexapi.service ~/.config/systemd/user/
cp codexapi/systemd/codexapi-reconciler.service ~/.config/systemd/user/
cp codexapi/systemd/codexapi-reconciler.timer ~/.config/systemd/user/

systemctl --user daemon-reload
systemctl --user enable --now codexapi.service
systemctl --user enable --now codexapi-reconciler.timer
```

查看状态：

```bash
systemctl --user status codexapi.service
systemctl --user status codexapi-reconciler.timer
```

## 示例

```bash
curl http://127.0.0.1:8080/healthz

curl -X POST http://127.0.0.1:8080/admin/sync \
  -H 'Authorization: Bearer your-secret'

curl http://127.0.0.1:8080/admin/tokens \
  -H 'Authorization: Bearer your-secret'

curl http://127.0.0.1:8080/v1/models \
  -H 'Authorization: Bearer your-secret'
```
