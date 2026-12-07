"""rsync 命令构建、执行、日志管理模块"""

import base64
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone

from . import remote_models, secret_store
from .models import get_task


def _get_data_dir():
    """返回数据目录（优先使用环境变量，否则使用当前运行目录下的 data）"""
    data_dir = os.environ.get("RSYNC_GUI_DATA")
    if data_dir:
        return data_dir

    return os.path.join(os.getcwd(), "data")


def _get_log_dir():
    return os.path.join(_get_data_dir(), "logs")


def _get_log_path(task_id, remote=False, rclone=False):
    log_dir = _get_log_dir()
    os.makedirs(log_dir, exist_ok=True)
    if rclone:
        return os.path.join(log_dir, f"rclone_task_{task_id}.json")
    if remote:
        return os.path.join(log_dir, f"remote_task_{task_id}.json")
    return os.path.join(log_dir, f"task_{task_id}.json")


# 内存字典 — 用于 WebSocket 实时推送和进程管理
task_logs: dict = {}
_running_procs: dict = {}


def _log_key(task_id, remote=False, rclone=False):
    if rclone:
        return f"rclone_{task_id}"
    if remote:
        return f"remote_{task_id}"
    return f"local_{task_id}"


def save_log_to_disk(task_id, log_data, remote=False, rclone=False):
    path = _get_log_path(task_id, remote=remote, rclone=rclone)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(log_data, f, ensure_ascii=False)


def load_log_from_disk(task_id, remote=False, rclone=False):
    path = _get_log_path(task_id, remote=remote, rclone=rclone)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


def tail_log(text, max_lines=200):
    """只保留最后 max_lines 行日志"""
    if not text:
        return text
    lines = text.split("\n")
    if len(lines) <= max_lines:
        return text
    return "\n".join(lines[-max_lines:])


# ---- SSH 主机密钥自动信任（内网 IP） ----


def _parse_endpoint(path):
    """解析 user@host:port:/path 或 user@host:/path → (host, port)；本地路径返回 None"""
    m = re.match(r"(?:[\w.-]+@)?([\w.-]+)(?::(\d+))?:", path or "")
    if not m:
        return None
    return m.group(1), int(m.group(2) or 22)


def _first_remote_endpoint(task):
    """返回 source/targets 中第一个远程端点；全为本地路径时返回 None"""
    for path in [task.get("source", "")] + json.loads(task.get("targets", "[]")):
        ep = _parse_endpoint(path)
        if ep:
            return ep
    return None


def _is_lan_host(host):
    """内网 IP 字面量（RFC1918/回环/链路本地/IPv6 ULA）→ True；域名与公网 IP → False"""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _fingerprint(key_line):
    """known_hosts 密钥行 → OpenSSH 指纹（SHA256:...），失败返回空串"""
    try:
        blob = base64.b64decode(key_line.split()[2])
        digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
        return "SHA256:" + digest
    except Exception:
        return ""


def _ensure_trusted_host_key(host, port):
    """
    内网主机密钥自动信任（TOFU，变更自动替换）：
    ssh-keyscan 取目标当前公钥，与 ~/.ssh/known_hosts 比对——
    无记录→追加（首次信任）；不同→ssh-keygen -R 后追加（目标可能重装）；相同→不动。
    返回日志注记（str）或 None（无需注记 / keyscan 失败，由 accept-new 兜底）。
    """
    new_lines = []
    for _ in range(3):
        try:
            proc = subprocess.run(
                ["ssh-keyscan", "-T", "5", "-p", str(port), host],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        new_lines = [
            ln
            for ln in proc.stdout.splitlines()
            if ln.strip() and not ln.startswith("#")
        ]
        if new_lines:
            break
        time.sleep(1)  # ssh-keyscan 对同主机连续扫描有节流，稍候重试
    if not new_lines:
        return None

    known_hosts = os.path.join(os.path.expanduser("~"), ".ssh", "known_hosts")
    os.makedirs(os.path.dirname(known_hosts), exist_ok=True)
    entry = host if port == 22 else f"[{host}]:{port}"

    def keys_of(lines):
        out = set()
        for ln in lines:
            fields = ln.split()
            if len(fields) >= 3:
                out.add((fields[1], fields[2]))
        return out

    try:
        found = subprocess.run(
            ["ssh-keygen", "-F", entry, "-f", known_hosts],
            capture_output=True,
            text=True,
        )
        old_lines = [
            ln
            for ln in found.stdout.splitlines()
            if ln.strip() and not ln.startswith("#")
        ]
    except OSError:
        return None

    old_keys, new_keys = keys_of(old_lines), keys_of(new_lines)
    if old_keys == new_keys:
        return None  # 已信任且无变化，静默

    if old_keys:
        subprocess.run(
            ["ssh-keygen", "-R", entry, "-f", known_hosts], capture_output=True
        )
        status = "主机密钥与已记录不一致（目标设备可能重装了系统），已自动替换"
    else:
        status = "首次连接，已自动信任其主机密钥"

    with open(known_hosts, "a", encoding="utf-8") as f:
        for ln in new_lines:
            f.write(ln + "\n")
    fps = sorted({fp for fp in (_fingerprint(ln) for ln in new_lines) if fp})
    return f"{status}（{' '.join(fps)}）"


def _prepare_ssh_askpass(passphrase):
    """
    为带密码短语的 SSH 私钥生成 SSH_ASKPASS 辅助脚本。
    脚本内容固定输出环境变量 RSYNC_GUI_SSH_PASS，passphrase 本身不落盘。
    返回 (附加环境变量 dict, 脚本路径)，调用方用完后删除脚本。
    """
    fd, path = tempfile.mkstemp(prefix="rsync_gui_askpass_", suffix=".sh")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\nprintf \'%s\\n\' "$RSYNC_GUI_SSH_PASS"\n')
    os.chmod(path, 0o700)
    env = {
        "SSH_ASKPASS": path,
        # OpenSSH >= 8.4：强制使用 SSH_ASKPASS，即使存在终端
        "SSH_ASKPASS_REQUIRE": "force",
        "RSYNC_GUI_SSH_PASS": passphrase,
    }
    # 旧版 OpenSSH 需要 DISPLAY 非空才会启用 SSH_ASKPASS
    if not os.environ.get("DISPLAY"):
        env["DISPLAY"] = ":0"
    return env, path


def build_rsync_cmd(task, remote=False, target=None):
    """
    根据任务配置构建 rsync 命令参数列表。
    归档模式勾选时用 -a，否则用 -rlt；再根据字段动态追加其他选项。
    remote 时传入 target 可精确解析本次连接的主机/端口。
    """
    cmd = ["rsync", "-a" if task.get("archive_mode", 1) else "-rlt"]

    if remote:
        # SSH 连接：-e "ssh [-p PORT] [-i KEY] [-o StrictHostKeyChecking=accept-new]"
        ep = (
            _parse_endpoint(target)
            or _parse_endpoint(task.get("source", ""))
            or _first_remote_endpoint(task)
        )
        if ep:
            host, port = ep
            ssh_opts = ["ssh", f"-p {port}"]
            if task.get("ssh_key"):
                ssh_opts.append(f"-i {task['ssh_key']}")
            if _is_lan_host(host):
                # 内网 IP：未知主机密钥自动信任（兜底，预检已处理常规情况）
                ssh_opts.append("-o StrictHostKeyChecking=accept-new")
            cmd.extend(["-e", " ".join(ssh_opts)])

    if task.get("verbose"):
        cmd.append("-v")
    if task.get("compress"):
        cmd.append("-z")
    if task.get("delete_mode"):
        cmd.append("--delete")
    if task.get("dry_run"):
        cmd.append("--dry-run")
    if task.get("timeout", 0) > 0:
        cmd.extend(["--timeout", str(task["timeout"])])
    if task.get("bandwidth_limit"):
        cmd.extend(["--bwlimit", task["bandwidth_limit"]])

    # 排除规则（换行分隔）
    if task.get("excludes"):
        for line in task["excludes"].split("\n"):
            line = line.strip()
            if line:
                cmd.extend(["--exclude", line])

    return cmd


def stop_task(task_id, remote=False):
    """
    强制停止正在执行的任务。
    返回 True 表示成功终止，False 表示任务未在运行。
    """
    key = _log_key(task_id, remote=remote)
    log = task_logs.get(key)
    if not log or not log.get("running"):
        return False

    proc = _running_procs.pop(key, None)
    if proc:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    log["running"] = False
    log["exit_code"] = -9
    log["output"] += "\n[已停止] 任务被用户强制终止\n"
    save_log_to_disk(task_id, dict(log), remote=remote)
    return True


def run_task(task_id, socketio=None, remote=False):
    """
    执行指定 id 的 rsync 任务。
    边执行边通过 WebSocket 推送输出，执行完毕持久化日志到磁盘。
    此函数会在单独线程中运行。
    """
    if remote:
        task = remote_models.get_task(task_id)
    else:
        task = get_task(task_id)
    if not task:
        return

    # 初始化日志条目
    log_entry = {
        "exit_code": None,
        "output": "",
        "running": True,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    key = _log_key(task_id, remote=remote)
    task_logs[key] = log_entry

    # 构建命令（逐目标解析连接主机）
    try:
        targets = json.loads(task["targets"])
    except (json.JSONDecodeError, TypeError):
        targets = []

    source = task["source"]

    # SSH 私钥密码短语：经 SSH_ASKPASS 非交互式传入（仅远程任务，运行时才解密）
    popen_env = None
    askpass_path = None
    if remote:
        enc = task.get("ssh_key_pass_enc", "")
        # 兼容未迁移的明文列
        passphrase = (
            secret_store.decrypt(enc) if enc else (task.get("ssh_key_pass") or "")
        )
        if enc and not passphrase:
            log_entry["output"] += (
                "\n[警告] 私钥口令解密失败（secret.key 与密文不匹配？），"
                "将按无私钥密码执行\n"
            )
        if passphrase:
            extra_env, askpass_path = _prepare_ssh_askpass(passphrase)
            popen_env = {**os.environ, **extra_env}

    for target in targets:
        # 内网 IP 目标：自动信任/替换主机密钥（域名与公网 IP 保持手动）
        if remote:
            ep = _parse_endpoint(target) or _parse_endpoint(source)
            if ep and _is_lan_host(ep[0]):
                note = _ensure_trusted_host_key(*ep)
                if note:
                    line = f"[主机密钥] {ep[0]}:{ep[1]} {note}\n"
                    log_entry["output"] += line
                    if socketio:
                        socketio.emit(
                            "log_update",
                            {
                                "task_id": task_id,
                                "line": line,
                                "remote": remote,
                                "rclone": False,
                            },
                        )

        full_cmd = build_rsync_cmd(task, remote=remote, target=target) + [
            source,
            target,
        ]

        try:
            proc = subprocess.Popen(
                full_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=popen_env,
            )

            # 记录进程以便强制停止
            _running_procs[key] = proc

            for line in iter(proc.stdout.readline, ""):
                if socketio:
                    socketio.emit(
                        "log_update",
                        {
                            "task_id": task_id,
                            "line": line,
                            "remote": remote,
                            "rclone": False,
                        },
                    )
                log_entry["output"] += line

            proc.wait()
            _running_procs.pop(key, None)

            if proc.returncode != 0:
                if log_entry["exit_code"] is None:
                    log_entry["exit_code"] = proc.returncode
                error_line = (
                    f"\n[错误] 目标 {target} 同步失败，退出码: {proc.returncode}\n"
                )
                log_entry["output"] += error_line

                # 主机密钥校验失败时给出修复指引
                out = log_entry["output"]
                if (
                    "Host key verification failed" in out
                    or "REMOTE HOST IDENTIFICATION HAS CHANGED" in out
                ) and "[提示]" not in out:
                    ep = _parse_endpoint(target) or _parse_endpoint(source)
                    h, p = ep if ep else ("host", 22)
                    log_entry["output"] += (
                        f"\n[提示] {h} 主机密钥未通过校验。\n"
                        f"  1) 若目标设备重装过系统，可改用内网 IP 作为地址，"
                        f"启用主机密钥自动信任；\n"
                        f"  2) 或手动执行一次 ssh -p {p} user@{h}，"
                        f"确认接受密钥后重试。\n"
                    )

        except FileNotFoundError:
            _running_procs.pop(key, None)
            msg = "\n[错误] rsync 命令未找到，请确认已安装 rsync\n"
            log_entry["output"] += msg
            if log_entry["exit_code"] is None:
                log_entry["exit_code"] = -1
        except Exception as e:
            _running_procs.pop(key, None)
            msg = f"\n[错误] 执行异常: {e}\n"
            log_entry["output"] += msg
            if log_entry["exit_code"] is None:
                log_entry["exit_code"] = -2

    if log_entry["exit_code"] is None:
        log_entry["exit_code"] = 0

    log_entry["running"] = False

    # 清理 askpass 辅助脚本
    if askpass_path:
        try:
            os.remove(askpass_path)
        except OSError:
            pass

    # 持久化到磁盘
    save_log_to_disk(task_id, dict(log_entry), remote=remote)

    if socketio:
        socketio.emit(
            "task_complete",
            {
                "task_id": task_id,
                "exit_code": log_entry["exit_code"],
                "remote": remote,
                "rclone": False,
            },
        )


def run_task_async(task_id, socketio=None, remote=False):
    """在后台线程中异步执行任务"""
    thread = threading.Thread(
        target=run_task,
        args=(task_id, socketio),
        kwargs={"remote": remote},
        daemon=True,
    )
    thread.start()
    return thread
