# 永恆北極星｜LINE 科學問答與測驗

在 LINE 問天文與科幻物理問題，或輸入「考我」開始五道星門的挑戰。問答由模型協助解說，測驗使用固定題庫，方便回頭核對每一題。

## 自行架設

1. 準備 Python 3.11，依[安裝指南](GUIDE.md)建立虛擬環境並安裝鎖定版本的套件。
2. 參考 [.env.example](.env.example) 在本機設定 LINE、通道與模型金鑰。請勿把真正的金鑰提交到 GitHub。
3. 在 Windows 執行 `.\scripts\start_app.ps1`，確認 [健康檢查](http://127.0.0.1:5000/health)有回應，再依指南設定 webhook。

`auto` 啟動時優先選擇已設定的 Google 金鑰，**不做執行時跨供應商自動切換**。進度存在機器人伺服器的 SQLite。

[題庫開發 Skill](skills/science-vault-quiz/SKILL.md)

[部署、費用設定、驗證與隱私](GUIDE.md)

## 授權

個人可免費自用、建置和私下修改。商用、再散布或對外提供代管服務需另取得書面許可。另允許非商業課堂教學。 [完整條款](LICENSE)
