# Portable 更新流程

当前便携包使用分层 package 更新。bootstrap 从 `state/current.json` 读取当前应用与各层版本，将新层 staging 到独立版本目录，再通过 pending state 切换指针。G2PW 资源位于 `pretrained-models`，Open JTalk 基础词典位于 `runtime`。

## 应用离线更新

构建 layered release 后，可生成相对某个已发布便携包的更新 ZIP：

```powershell
Set-Location desktop
npm run package:update:offline -- -LayeredReleaseRoot <release-root> -ReleaseId v0.2.4 -BaselineCurrentJson <old-current.json> -OutputRoot <output-root>
```

`-Full` 会把所有非 runtime 应用层放入应用包。应用包从不替换 Python/CUDA runtime。未随包携带的层会写入 manifest `requirements`，客户端只有在已安装版本满足这些精确版本要求时才会应用更新。缺少组件或版本不匹配时，bootstrap 会拒绝候选。

生成的 `NeoTTS-Update-v0.2.4.zip` 可放在 portable 根目录，启动 `NeoTTS.exe` 后自动检测。bootstrap 只扫描便携根目录一级，并会先把包移入 `cache/offline-update/inbox/`；目录中的应用层包和 runtime 包可同时存在，runtime 会先处理，应用包留待下一次启动。

## 独立 runtime 离线更新

cu128 示例：

```powershell
npm run package:runtime:offline -- -LayeredReleaseRoot <release-root> -RuntimeVersion py311-cu128-v3 -MinAppVersion v0.2.0 -OutputRoot <output-root>
```

cu118 使用对应版本标识，例如 `py311-cu118-v3`。runtime 更新清单可选声明 `-MaxAppVersion`。客户端还会要求：

- 目标 Python 主次版本和 CUDA 变体与当前 runtime 相同，runtime 修订号更高；
- 当前应用版本满足 runtime 包的最小/最大版本范围；
- 候选 runtime 自身可以导入应用核心、运行 Open JTalk 字典，并在 CUDA 可用时完成一次 CUDA smoke test。

runtime 更新只切换 runtime package，应用 `releaseId` 保持不变。确认成功后，旧状态保存在 `state/previous.json`；启动失败时恢复到旧状态。Python/CUDA runtime 暂不通过在线更新替换。

## 在线检查配置

portable 根目录带有 `update-service.json`。当前模板预填公网地址并设置 `enabled: true`；服务器端口尚未开放时，自动检查失败会静默处理，手动检查会显示连接错误。服务器准备好后在 VPS 开放该端口，并配置静态文件服务：

```json
{
  "enabled": true,
  "baseUrl": "https://47.96.190.20:58473/updates"
}
```

bootstrap 将请求 `baseUrl/channels/stable/latest.json`，校验 `manifestSha256` 后获取 manifest，再缓存该次检查得到的 latest/manifest 快照供用户确认下载，避免下载时悄悄切换到另一版元数据。当前模板预设地址为 `https://47.96.190.20:58473`；服务器需配置受信任且包含该公网 IP 的 TLS 证书，在该端口提供 HTTPS，并将 `/updates/` 映射到静态更新目录。证书签发和自动续期还需按 CA 要求开放验证端口。也可通过 `NEO_TTS_UPDATE_BASE_URL` 或 `NEO_TTS_UPDATE_LATEST_URL` 覆盖 portable 配置。

在线 release 只用于 application 更新；runtime 会转换成精确兼容版本 requirements，不会在线下载替换。所有脚本均由维护者显式调用，不会自动连接或上传到公网服务器。

## 在线快照与手动部署

完成 layered release 后，在 desktop 目录运行：

```powershell
npm run package:update:online -- -LayeredReleaseRoot <release-root> -ReleaseId v0.2.4
```

输出为 `<release-root>/online/`，已存在的输出目录拒绝覆盖。它包含 `releases/v0.2.4/manifest.json`、该 release 自己的 `packages/` 和 `channels/stable/latest.json`。组件地址相对 updates 根目录解析；清单与包在生成时校验 SHA-256。源 layered release 不会被修改。客户端与构建端默认地址统一由 `update-service.json` 提供。

维护者自行上传完整 online 目录后，在服务器上手动运行发布工具（脚本本身不联网）：

```sh
python3 publish-online-update.py --snapshot /path/to/uploaded/online --web-root /var/www/updates
```

工具先校验源和复制后的文件，再安装不可变 `releases/<releaseId>/`，最后用 `os.replace` 原子切换 latest。已存在 release 拒绝覆盖；失败不会先修改旧 latest。`.publish.lock` 防止并发发布；进程被强杀后需维护者确认没有发布进程再处理残留锁与未启用的 release，不要盲目删除旧版本。

Nginx 示例位于 `nginx-updates.conf.example`。维护者自行配置证书路径、TLS 自动续期、防火墙和站点，执行 `nginx -t` 后再重载。只读 latest 必须禁止缓存；版本目录支持 Range 下载并长期缓存。公网 HTTPS 验收需实际证书和服务器配置，本地 TLS 集成测试不代表公网已部署。

## 发布边界与验证

- `npm run package:update` / `package:update:cu118` 负责构建 layered release；`package:update:online` 准备在线快照；`package:update:offline` 生成应用离线包；`package:runtime:offline` 生成 runtime 离线包。
- 应用离线包和 runtime 离线包都会校验包内外的 SHA-256；发布脚本不会覆盖已有最终 ZIP，也不会改写源 layered release 入口。
- 检查相关脚本与用户界面：`npm exec -- vitest run tests/layeredReleaseScripts.test.ts tests/backend.process.test.ts`，frontend：`npm exec -- vitest run tests/useAppUpdate.test.ts tests/updateDialog.test.ts`。
- 更新器状态机：在 `launcher/` 运行 `go test ./internal/bootstrap ./internal/updateagent ./cmd/bootstrap`。
- 完整便携包与真实 cu118/cu128 runtime 的端到端验证需要对应构建缓存和 Windows GPU runtime；仅通过单元测试不代表已完成这类实机验收。
