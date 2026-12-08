"""获取每个仓库的正确 GitLab 路径和 MR URL。"""
import json
import os
import subprocess
import sys

REPOS_ROOT = "/home/momobot/repos"


def get_gitlab_path(repo_id):
    """从 git remote origin URL 提取正确的 GitLab 命名空间路径。"""
    repo_path = os.path.join(REPOS_ROOT, repo_id)
    if not os.path.isdir(repo_path):
        return None
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=repo_path, capture_output=True, text=True, timeout=10,
    )
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    # https://git.wemomo.com/live/soulchill/room-web.git -> live/soulchill/room-web
    if "git.wemomo.com/" in url:
        path = url.split("git.wemomo.com/")[1]
        if path.endswith(".git"):
            path = path[:-4]
        return path
    return None


def main():
    with open(sys.argv[1]) as f:
        results = json.load(f)

    fixed = []
    for r in results:
        repo_id = r["repo_id"]
        gitlab_path = get_gitlab_path(repo_id)
        r["gitlab_path"] = gitlab_path or repo_id
        if r.get("status") == "success" and "mr_iid" in r:
            r["mr_url"] = f"https://git.wemomo.com/{gitlab_path}/-/merge_requests/{r['mr_iid']}"
        fixed.append(r)
        print(f"{repo_id} -> {gitlab_path}", file=sys.stderr)

    json.dump(fixed, sys.stdout, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
