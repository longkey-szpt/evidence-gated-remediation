#!/usr/bin/env python3
"""AIOps Mininet 测试床。

拓扑：1 台核心交换机、2 台汇聚交换机、4 台接入交换机、
      8 台客户端和 2 台服务器。

在 Ubuntu 中运行：
    sudo mn -c
    sudo python3 topo.py

只启动、自检并退出（不进入 Mininet CLI）：
    sudo python3 topo.py --no-cli

跳过自动检查：
    sudo python3 topo.py --skip-check
"""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

from mininet.cli import CLI
from mininet.link import TCLink
from mininet.log import error, info, setLogLevel
from mininet.net import Mininet
from mininet.nodelib import LinuxBridge


SERVER1_IP = "10.0.0.11"
SERVER2_IP = "10.0.0.12"
LOG_DIR = Path("/var/log/aiops")


def build_topology(net):
    """创建三层树状网络，返回后续实验需要的节点和链路对象。"""
    topology_variant = os.environ.get("AIOps_TOPOLOGY", "tree")
    access_bandwidth = int(os.environ.get("AIOps_ACCESS_BW", "100"))
    switch_names = ["s1", "s2", "s3", "s4", "s5", "s6", "s7"]
    switches = {
        name: net.addSwitch(name)
        for name in switch_names
    }

    servers = {
        "srv1": net.addHost("srv1", ip=f"{SERVER1_IP}/24"),
        "srv2": net.addHost("srv2", ip=f"{SERVER2_IP}/24"),
    }

    links = {}

    def connect(node1, node2, bandwidth):
        """添加链路，并以 节点1-节点2 为键保存链路对象。"""
        name = f"{node1.name}-{node2.name}"
        links[name] = net.addLink(node1, node2, bw=bandwidth)

    # 服务器区及核心—汇聚链路。
    connect(servers["srv1"], switches["s1"], 1000)
    if topology_variant == "asymmetric":
        connect(servers["srv2"], switches["s3"], 1000)
    elif topology_variant == "tree":
        connect(servers["srv2"], switches["s1"], 1000)
    else:
        raise ValueError(f"未知拓扑变体：{topology_variant}")
    connect(switches["s1"], switches["s2"], 1000)
    connect(switches["s1"], switches["s3"], 1000)

    # 汇聚—接入链路。
    for aggregation, access in (
        ("s2", "s4"),
        ("s2", "s5"),
        ("s3", "s6"),
        ("s3", "s7"),
    ):
        connect(switches[aggregation], switches[access], access_bandwidth)

    # 每台接入交换机连接两台客户端。
    clients = []
    for index, access_name in enumerate(("s4", "s5", "s6", "s7")):
        for offset in range(2):
            host_number = index * 2 + offset + 1
            host_name = f"h{host_number}"
            host = net.addHost(
                host_name,
                ip=f"10.0.0.{100 + host_number}/24",
            )
            connect(host, switches[access_name], access_bandwidth)
            clients.append(host)

    return {
        "switches": switches,
        "servers": servers,
        "clients": clients,
        "links": links,
    }


def start_process(host, command, log_path):
    """在指定 Mininet 节点中启动进程，并将输出写入日志。"""
    with log_path.open("w", encoding="utf-8") as log_file:
        process = host.popen(
            command,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    return process


def start_services(topo):
    """启动 srv1 的 HTTP 服务和 srv2 的 iperf3 服务。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    srv1 = topo["servers"]["srv1"]
    srv2 = topo["servers"]["srv2"]

    services = {
        "HTTP": start_process(
            srv1,
            [
                "python3",
                "-m",
                "http.server",
                "80",
                "--bind",
                SERVER1_IP,
                "--directory",
                "/tmp",
            ],
            LOG_DIR / "http_srv1.log",
        ),
        "iperf3": start_process(
            srv2,
            ["iperf3", "-s", "--bind", SERVER2_IP, "-p", "5201"],
            LOG_DIR / "iperf_srv2.log",
        ),
        "iperf3_background": start_process(
            srv2,
            ["iperf3", "-s", "--bind", SERVER2_IP, "-p", "5202"],
            LOG_DIR / "iperf_srv2_background.log",
        ),
    }

    # 给服务一个很短的启动时间，随后检查进程是否异常退出。
    time.sleep(0.5)
    failed = [
        name
        for name, process in services.items()
        if process.poll() is not None
    ]
    if failed:
        stop_services(services)
        raise RuntimeError(
            "以下服务启动失败："
            + ", ".join(failed)
            + f"。请查看 {LOG_DIR} 中的日志。"
        )

    info("*** 服务已启动：srv1=HTTP(80)，srv2=iperf3(5201/5202)\n")
    return services


def run_check(host, command):
    """执行检查命令，返回 (是否成功, 输出)。"""
    stdout, stderr, return_code = host.pexec(command)
    output = (stdout + stderr).strip()
    return return_code == 0, output


def check_baseline(topo):
    """检查跨交换机连通性及 HTTP 服务，不代替完整 pingall。"""
    srv1 = topo["servers"]["srv1"]
    srv2 = topo["servers"]["srv2"]
    clients = topo["clients"]

    checks = (
        (
            "h1 -> srv1 ICMP",
            clients[0],
            ["ping", "-c", "2", "-W", "1", SERVER1_IP],
        ),
        (
            "h8 -> srv2 ICMP",
            clients[-1],
            ["ping", "-c", "2", "-W", "1", SERVER2_IP],
        ),
        (
            "h1 -> srv1 HTTP",
            clients[0],
            [
                "curl",
                "--silent",
                "--show-error",
                "--fail",
                "--max-time",
                "3",
                "--output",
                "/dev/null",
                f"http://{SERVER1_IP}/",
            ],
        ),
    )

    passed = 0
    for name, host, command in checks:
        success, output = run_check(host, command)
        if success:
            passed += 1
            info(f"*** [OK] {name}\n")
        else:
            error(f"*** [FAIL] {name}\n{output}\n")

    # 明确读取服务器对象，便于调试时确认拓扑引用有效。
    assert srv1.IP() == SERVER1_IP
    assert srv2.IP() == SERVER2_IP

    info(f"*** 基础检查：{passed}/{len(checks)} 项通过\n")
    return passed == len(checks)


def stop_services(services):
    """只清理由本脚本启动的服务进程。"""
    for process in services.values():
        if process.poll() is None:
            process.terminate()

    for process in services.values():
        if process.poll() is not None:
            continue
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def parse_args():
    parser = argparse.ArgumentParser(description="启动 AIOps Mininet 测试床")
    parser.add_argument(
        "--no-cli",
        action="store_true",
        help="自检后退出，不进入 mininet> 交互界面",
    )
    parser.add_argument(
        "--skip-check",
        action="store_true",
        help="跳过启动后的基础连通性检查",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    setLogLevel("info")

    # LinuxBridge 提供普通二层转发，无需控制器或 OpenFlow 流表。
    net = Mininet(
        controller=None,
        switch=LinuxBridge,
        link=TCLink,
        autoSetMacs=True,
        autoStaticArp=True,
    )
    services = {}
    checks_ok = True

    try:
        topo = build_topology(net)
        net.start()
        services = start_services(topo)

        info("*** 拓扑就绪：7 交换机 / 8 客户端 / 2 服务器\n")
        if not args.skip_check:
            checks_ok = check_baseline(topo)

        if args.no_cli:
            return 0 if checks_ok else 1

        info("*** 可继续执行：pingall\n")
        info("*** HTTP 测试：h1 curl -I http://10.0.0.11\n")
        info("*** 带宽测试：h1 iperf3 -c 10.0.0.12 -t 3\n")
        info("*** 输入 exit 退出并清理测试床\n")
        CLI(net)
        return 0 if checks_ok else 1
    finally:
        stop_services(services)
        net.stop()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        info("\n*** 用户中断，正在清理测试床\n")
        sys.exit(130)
