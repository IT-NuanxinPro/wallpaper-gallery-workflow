# 图床预约批次兼容补丁

远端仓库：`IT-NuanxinPro/nuanXinProPic`。

基准提交：`178d996e803315f3b82e6aee2da36f121cddc8b1`，2026-12-11 通过 GitHub API 只读取得。文件 blob SHA 记录在同目录 `image-repository-compat-base.json`。

`image-repository-compat.patch` 仅修改：

- `.github/workflows/sync-all.yml`：默认 Bing 同步只上传 Bing JSON，使用独立统计分支；静态总数沿用现有 `stats.json`，静态新增为 0，不将 rebase 带入的预约图片计入 Bing release 或执行摘要。
- `scripts/upload-r2.sh`：增加 `--bing-only`，只同步 `bing/meta/`，不访问静态媒体目录；`--full` 与原增量调用保持原目录范围。
- `scripts/lib/bing-only-stats.mjs`：只更新 Bing 总数和本次 Bing release，保留静态/视频总数、已有系列扩展字段和 release 历史；现有统计无效时停止。
- `scripts/process-metadata.js`：即时/手动重建保留预约的稳定 id、batchId、batchSize、fileId、sha，原有 createdAt/cdnTag 继续保留。
- `scripts/lib/timestamps.mjs`：数字版本的新增统计排除已由可达预约 tag 独立发布的图片，避免重复计数。
- `scripts/images/tests/test_metadata_compat.mjs`：覆盖目录重建字段保留与预约后即时新增统计。
- `scripts/images/tests/test_bing_sync_compat.mjs`：使用模拟 AWS/Git 可执行程序验证 Bing 上传范围、统计保留、手动全量范围及 rebase 冲突停止。

已在只包含上述远端脚本的临时目录执行 `git apply --check`、应用补丁并运行 8 个 Node 测试，全部通过；所有工作流 shell 片段及上传脚本的 `bash -n` 检查通过。AWS 和 Git 副作用均由 fixture 替身截获。没有修改或读取本地图床，没有远端写入。

远端生产调用核对：`.github/workflows/sync-all.yml:198` 在手动 Gitee 同步发生静态图片变化时调用 `process-metadata.js --force`。该工作流没有调用 `generate-data.js`；后者输出 `public/data`，未发现当前生产工作流使用，因此本补丁不修改它。该旧扫描器无法保留冻结审核清单，不应用于预约发布目录。

默认定时及未选择 Gitee/全量的手动运行使用 Bing-only 分支。显式选择 `sync_wallpaper=true` 或 `full_sync=true` 保留现有完整同步功能。原 `scripts/lib/push-with-rebase.sh` 已在同一基准只读核对，仍由 `set -euo pipefail` 在 rebase 冲突时停止；没有添加 `--force`、`ours/theirs` 或覆盖冲突。跨仓库 Actions 的 concurrency 不能构成同一把锁，手动完整同步仍应避免与预约发布同时运行；若发生冲突，人工核对后重跑，不能盲目覆盖远端目录。

生产启用前，应先确认远端相关文件仍匹配记录的基准，再审查并应用补丁；若文件已变化，应重新基于新版本生成补丁。随后运行：

```sh
git apply --check image-repository-compat.patch
git apply image-repository-compat.patch
node --test scripts/images/tests/test_metadata_compat.mjs scripts/images/tests/test_bing_sync_compat.mjs
bash -n scripts/upload-r2.sh
```

提交和推送需要单独授权；本次仅交付补丁。
