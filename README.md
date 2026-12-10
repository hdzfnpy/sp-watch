# Smokingpipes 补货监控 · 免费版（GitHub Actions，不买机器）

盯 Esoterica / Balkan Sobranie / Germain's 三个稀有品牌页，只在「缺货 → 有货」跳变时推企业微信。
零成本：公开仓库的 Actions 分钟数不限。

**为什么不用 Cloudflare Workers**：实测同一台机器、同一秒——
- `curl_cffi`（伪装浏览器 TLS 指纹）→ **HTTP 200**，商品能解析
- Node 原生 `fetch`（无指纹伪装）→ **HTTP 403**，Cloudflare 挑战页

拦的不是 IP 而是客户端指纹。Workers 的 `fetch()` 不能伪装指纹；GitHub Actions 跑 Python + `curl_cffi` 可以。

**代价**：GitHub 定时最短 5 分钟，高峰期可能延后 5–30 分钟。抢「几小时卖不完」的补货够用，抢「几分钟售罄」的首发会慢半拍。

---

## 只剩 2 步

### 1. 配企业微信 webhook
仓库 Settings → Secrets and variables → Actions → New repository secret
- Name: `SP_WECOM_WEBHOOK`
- Secret: `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxxx`

（机器人 webhook：企微群 → 右上角「…」→ 群机器人 → 添加 → 复制）

### 2. 手动跑一次验证
Actions → sp-watch → Run workflow，预期：
```
OK Esoterica: 26 款, 在售 0
OK Balkan Sobranie: 1 款, 在售 0
OK Germain's: 15 款, 在售 0
state saved (first_run=True jumped=False alerts=0)
```
验证推送通道：把 job 的 run 临时改成 `python sp_watch_ci.py --test-push`，群里应收到测试消息。

之后每 5 分钟自动跑；只在跳变时推企微并提交 `state.json`；`keepalive.yml` 每月提交一次时间戳，防止公开仓库 60 天无活动被自动停掉定时任务。

---

## 已验证 / 未验证

**已在本机用真实站点验证**
- 解析：Esoterica 26 款、Balkan Sobranie 1 款、Germain's 15 款，缺货识别正确
- 有货判定对照：Peterson 21/21、Mac Baren 5/5 在售，价格正确
- 跳变告警：模拟 Penzance 8oz 转有货 → 文案正确、只推一次
- 状态持久化：首轮存基线；无跳变时 `state.json` md5 不变（不产生空提交）
- 频率教训：本地连跑两次即触发 `HTTP 429` —— 5 分钟已是安全下限，不要调更快

**未验证**
- GitHub runner（Azure 美国）的 IP 会不会被额外拦。日志里会显示 `FAIL <品牌>(blocked)`；第一次 run 就能看到。

---

## 参数

`sp_watch_ci.py` 顶部：
- `BRANDS`：加品牌一行，如 `("Samuel Gawith", "/pipe-tobacco/samuel-gawith/")`
- `REMIND_HOURS`：仍在售的重复提醒间隔（默认 12 小时）
- `FIRST_RUN_ALERT`：首次部署是否立刻告警现有库存（默认 False）

---

## 可选：把粒度压到 1 分钟

`workflow_dispatch` 不受 5 分钟限制。用免费 Cloudflare Worker 每分钟调 GitHub API 触发：
```js
fetch(`https://api.github.com/repos/hdzfnpy/sp-watch/actions/workflows/watch.yml/dispatches`, {
  method: 'POST',
  headers: { authorization: `Bearer ${env.GH_TOKEN}`, accept: 'application/vnd.github+json',
             'content-type': 'application/json', 'user-agent': 'sp-watch' },
  body: JSON.stringify({ ref: 'main' }),
})
```
需要一个 fine-grained token（仅该仓库 Actions:write）。建议只在盯爆款那几天开。

---

## 海关提醒

烟丝属限制进境物品，邮寄进境有免税额与限值，超限退运或征税。少量自用、如实申报。
