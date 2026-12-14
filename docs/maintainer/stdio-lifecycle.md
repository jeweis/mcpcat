# stdio 进程回收与 Docker 并发验收

## 复验

在后端根目录使用包含当前依赖的开发镜像。脚本需要 Linux、cgroup v2、独立 PID 命名空间和临时数据库。特意不启用 init，让测试进程担任 PID 1，以便发现监督器遗漏的孤儿。生产部署仍建议开启 init。

```bash
docker build -t mcpcat:dev .
run_lifecycle_probe() {
  docker run --rm --network none --no-healthcheck --pids-limit 160 \
    --memory 1g --cpus 2 --entrypoint python -e PYTHONPATH=/app \
    -v "$PWD/app:/app/app:ro" -v "$PWD/scripts:/app/scripts:ro" \
    mcpcat:dev -u "$@"
}
run_lifecycle_probe -m scripts.probe_stdio_soak --seconds 600 --workers 6
run_lifecycle_probe -m scripts.probe_stdio_soak --seconds 300 --workers 9
run_lifecycle_probe -m scripts.probe_inspector_lifecycle
```

监督器专项用例按仓库相对目录定位文件，单独挂载测试目录运行。

```bash
docker run --rm --network none --no-healthcheck --entrypoint python \
  -v "$PWD/app:/app/app:ro" -v "$PWD/tests:/app/tests:ro" \
  mcpcat:dev /app/tests/test_stdio_reaping.py
```

## 回收边界

- 每次连接的 Linux 监督器只接管本进程树内的孤儿。直接子进程由 Popen 等待并报告退出码，避免跨连接收割。若无法启用 subreaper，需依靠容器 init 兜底。
- 启动器可以退出并由后代继续提供 stdio。监督器释放自己的 stdout，等待输入关闭或终止信号后才清理仍存活的后代。对忽略终止信号的进程有界升级至强制结束。
- stderr 读取线程启动失败时关闭管道两端。会话退出时给日志留出排空时间，避免额外创建等待线程。目录刷新每个 Provider 同时最多探测 4 个 stdio 来源，用户工具调用不共用此限制。
- 测试台停机时先等待过期扫描结束，关闭执行任务和订阅，再退出服务生命周期。已提交的业务工具不自动重放。

## 2026-12-14 验收记录

本地 Linux 容器挂载工作区代码，使用 Node 和 Python 测试上游。每三条连接有一条故意派生短命辅助进程且不等待。旧版运行 96 次后静置 3 秒仍有 32 个僵尸进程。修复后两轮独立容器的结果如下。

| 并发 | 时长 | 工具发现及调用次数 | 空闲进程 | 空闲僵尸 | 描述符基线与结束 |
| --- | --- | --- | --- | --- | --- |
| 6 | 10 分钟 | 2940 | 1 | 0 | 7 / 7 |
| 9 | 5 分钟 | 1431 | 1 | 0 | 7 / 7 |

首轮验证回收，第二轮同时验证去除额外等待线程，结束时只有 1 个任务。长调用过程中，夹具尚未退出时可能看到归它所有的短暂 Z 状态辅助进程。监督器只能在父进程退出后接管，验收关注空闲后是否继续累积。

双身份 HTTP 测试覆盖 24 次快调用、4 次 35 秒长调用、6 次取消、4 次主动崩溃，期间刷新目录 8 次。检查返回内容、并发进程隔离及每个调用标记只出现一次。扩展轮将来源超时设为 240 秒，两条 180 秒调用与 84 次快调用、6 次取消、4 次崩溃、32 次刷新并行，正常调用均完成，未重复执行，空闲时恢复到 1 个进程、0 个僵尸。

另用 Context7 和 mcp-server-time 做 12 轮共 48 次真实连接，验证工具发现和时间查询。将 PID 配额分别降至 1、2、3 的独立故障注入中，15 次启动失败均识别为资源不足，描述符保持稳定。

以上验证未访问用户数据库。单次 mysql_query 断开仍需同时间的上游退出码、stderr 与容器资源计数才能归因。现场检查见[运行管理与诊断](../user/mcp-runtime.md)。
