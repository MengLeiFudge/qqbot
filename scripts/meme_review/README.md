# 表情审核

打开 `http://127.0.0.1:8799` 审核待入库表情，查看归档和在库图片，也可以改描述、移动分类、归入私密或删除。恢复和重新分类由后台队列处理。审核页和 MaiBot 共用 `data/shared/meme_manager` 的图库、索引和跨进程锁。

从 QQBot 仓库根目录安装独立的 Python 环境。

```powershell
uv venv --python 3.14 data/local/meme-review/.venv
uv pip install --python data/local/meme-review/.venv/Scripts/python.exe Pillow==13.0.0
```

恢复和重新分类使用图片模型。把实际 CPA 地址、客户端密钥和模型名填入 `data/local/meme-review/vision.json`。该文件仅保存在本机。

```json
{
  "base_url": "http://127.0.0.1:8317/v1",
  "api_key": "填写本机 CPA 客户端密钥",
  "model": "qqbot-deepseek-flash"
}
```

启动服务后会打开审核页。已有服务时直接访问 8799。使用 `--no-browser` 可以只启动服务，前台启动时按 `Ctrl+C` 结束。

```powershell
.\data\local\meme-review\.venv\Scripts\python.exe -m scripts.meme_review.server
```

手工审核记录保存在 `data/local/meme-review/review_applied.log`。模型不可用时恢复和重分类仍按原规则归入 `see`。
