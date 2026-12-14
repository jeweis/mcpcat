"""Linux 专属监督器回归。测试进程从不接管其他用例的子进程。"""

import json
import select
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SUPERVISOR = Path(__file__).resolve().parents[1] / "app/services/process_supervisor.py"


@unittest.skipUnless(sys.platform == "linux", "需要 Linux 子进程收养语义")
class SupervisorTests(unittest.TestCase):
    """用独立解释器验证连接关闭与后代存活范围。"""

    def launch(self, program: str) -> subprocess.Popen:
        """运行监督器并为失败测试设置有界清理。"""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.report = Path(folder.name) / "attempt.json"
        process = subprocess.Popen(
            [
                sys.executable,
                str(SUPERVISOR),
                str(self.report),
                sys.executable,
                "-c",
                program,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.addCleanup(process.__exit__, None, None, None)
        self.addCleanup(process.kill)
        return process

    def test_launcher_handoff_keeps_stdio_until_eof(self) -> None:
        """启动器提前结束后，实际提供 stdio 的后代仍应能处理请求。"""
        server = """
import time, sys
time.sleep(.4)
print('ready', flush=True)
for line in sys.stdin:
    print(line.strip(), flush=True)
"""
        process = self.launch(
            f"import subprocess,sys; subprocess.Popen([sys.executable,'-c',{server!r}])"
        )
        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
        self.assertEqual(process.stdout.readline(), "ready\n")
        process.stdin.write("echo\n")
        process.stdin.flush()
        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
        self.assertEqual(process.stdout.readline(), "echo\n")
        process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0)

    def test_terminate_reaps_stubborn_leader(self) -> None:
        """忽略 EOF 和 TERM 的上游在 SDK 强杀监督器前完成回收。"""
        process = self.launch("""
import os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpid(), flush=True)
time.sleep(12)
""")
        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
        pid = int(process.stdout.readline())
        process.terminate()
        process.communicate(timeout=2)
        self.assertFalse(Path(f"/proc/{pid}").exists())
        report = json.loads(self.report.read_text())
        self.assertTrue(report["shutdown"])
        self.assertEqual(report["exit_code"], -9)

    def test_detached_helper_reaped_after_crash(self) -> None:
        """即使主程序异常退出、后代另起会话且忽略 TERM，也要收割并保留退出码。"""
        helper = """
import signal, time, os
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpid(), flush=True)
time.sleep(12)
"""
        process = self.launch(f"""
import subprocess,sys
p = subprocess.Popen([sys.executable, '-c', {helper!r}], start_new_session=True,
                     stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
print(p.stdout.readline().decode().strip(), flush=True)
sys.exit(7)
""")
        pid = int(process.communicate(timeout=4)[0])
        self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertEqual(json.loads(self.report.read_text())["exit_code"], 7)
        self.assertEqual(process.returncode, 7)


if __name__ == "__main__":
    unittest.main()
