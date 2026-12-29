"""Failure-only diagnostics for queue clients. Never retry a write to diagnose it."""

import errno
import os
import stat
import sys


def hint(code):
    if code == errno.EROFS:
        return ("队列路径只读。在 Codex 等沙箱内可申请本次写入授权或改用普通终端。"
                "普通终端也报只读时，请管理员检查挂载状态。")
    if code in (errno.EACCES, errno.EPERM):
        return "访问被拒绝。请核对当前账号、目录权限、文件属主和 ACL。仅沙箱内失败时请检查授权。"
    if code == errno.ENOLCK:
        return "请管理员检查队列文件系统的锁支持和系统资源。"
    if code in (errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.ELOOP, errno.EEXIST):
        return "请核对 TASKQUEUE_CONF 和 STATE_DIR，并请管理员检查报错路径是否存在、类型是否正确。"
    if code == errno.ENOSPC:
        return "请检查队列所在文件系统的可用空间和 inode。"
    if code == errno.EDQUOT:
        return "磁盘配额已用尽。请清理个人文件或联系管理员调整配额。"
    return "请将上面的路径和系统错误提供给管理员排查。"


def describe(action, exc):
    return f"错误: {action}，{exc}\n提示: {hint(exc.errno)}"


def write_hint(path):
    # Bash redirections leave the original error on stderr but expose no errno.
    # Check only observable conditions, without parsing localized error text.
    parent = os.path.dirname(path) or "."
    try:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            info = None
        if info and stat.S_ISDIR(info.st_mode):
            return hint(errno.EISDIR)
        fs = os.statvfs(parent)
        if fs.f_flag & os.ST_RDONLY:
            return hint(errno.EROFS)
        if info and stat.S_ISREG(info.st_mode) and not os.access(path, os.W_OK):
            return (f"当前 UID {os.getuid()}，文件属主 UID {info.st_uid}，"
                    f"权限 {stat.S_IMODE(info.st_mode):04o}。{hint(errno.EACCES)}")
        if not os.access(parent, os.W_OK | os.X_OK):
            return hint(errno.EACCES)
        if (fs.f_blocks and not fs.f_bavail) or (fs.f_files and not fs.f_favail):
            return hint(errno.ENOSPC)
    except OSError as exc:
        return hint(exc.errno)
    return "请根据系统错误检查队列路径的访问权限、可用空间和用户磁盘配额。"


if __name__ == "__main__":
    print("提示: " + write_hint(sys.argv[1]), file=sys.stderr)
