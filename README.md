# 美股投研台（全免费方案）

每个美股交易日收盘后，GitHub Actions 自动：取 SEC 财报和行情 → 让 Gemini 解读 → 校验 → 存档预测 → 验收到期预测 → 更新 report.json。网页（index.html）读取 report.json 显示。

## 两个部分
1. **个人分析**：网页上有 5 个输入框，输入代码后点“提交分析”，会复制代码并打开 GitHub 的运行页面，在那里点 Run workflow 即可。
2. **系统推荐**：每个美股交易日收盘后自动扫描 SEC 上市公司名单加常见 ETF（先过滤成交额太低的），选出评分最高的 5 只做完整分析。也可以点网页上的“系统更新”随时手动更新。

行情来自 Yahoo Finance（不需要密钥）。Stooq 已经要求密钥，所以不再使用。

## 只需做一次的设置
1. 在 GitHub 新建一个**公开**仓库，把本文件夹所有文件上传（包括隐藏的 .github 文件夹）。
2. 到 Google AI Studio 申请免费 Gemini 密钥，记下一个 Flash 类模型的名字。
3. 仓库 Settings → Secrets and variables → Actions：
   - Secrets 新建 GEMINI_API_KEY（填密钥）
   - Variables 新建 GEMINI_MODEL（填模型名）、SEC_UA（填「你的名字 你的邮箱」，SEC 要求）
4. Settings → Pages：Source 选 main 分支的根目录。
5. Actions 页面 → daily → Run workflow，手动跑一次。
6. 约一分钟后，用 https://你的用户名.github.io/仓库名/ 打开网页。

## 注意
- 密钥只放在 Secret 里，不要写进任何文件。
- 预测要满 5 个交易日才会出成绩；样本少于 30 条时，不要对外宣传准确率。
- 评级、宏观事件、财报日历暂未接入，会显示“数据缺失”。
- 公开仓库会让预测记录全部公开，这是有意的。
