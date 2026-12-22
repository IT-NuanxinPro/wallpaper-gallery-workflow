# 预约发布版本兼容补丁

`release-version-compat.patch` 用于远端图床仓库，不需要下载媒体或拉取本地图床。

- 基准提交：`2b80f40c96f11eb37e05914811ed1f3863974e86`。
- `.github/workflows/sync-all.yml` 基准 blob：`4643eb58a655cc850a66e333bebd7b864094abb2`。
- 新增 `scripts/lib/reserve-release-tag.mjs`，内容与工作流仓库同名脚本一致。
- Bing 先提交媒体，再原子保留数字版本，之后才写时间戳和统计。与预约同时占用同一版本时，失败方重新计算下一版，不覆盖已有标签。
- 数字标签固定在本次媒体提交；后续 JSON 和统计继续更新 main，与即时图片现有发布方式一致。
- 同一媒体提交重试复用原版本，资源批次标签不参与数字版本计算。
- 新建 Release 使用 `make_latest=legacy`，已有 Release 重试仅更新正文，不强制抢占 latest。

应用前重新核对远端文件及基准，执行 `git apply --check`；只检出 workflow 与 scripts。无需改动历史资源标签和已发布图片的 `cdnTag`。

验证：`node --test scripts/lib/reserve-release-tag.test.mjs`。测试使用临时本地 Git 仓库，覆盖抢号、版本进位、注解标签、原提交重试和即时流程恢复。
