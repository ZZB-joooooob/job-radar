# job-radar

每天自动检查目标公司官网上新开的美国模拟 / 混合信号 / PMIC 芯片设计岗位。

- **什么时候跑**：每天 9:07 am PST（夏令时 10:07 am PDT），由 GitHub Actions 运行。GitHub 的定时常常晚几个小时，早点跑是为了赶在 5:40 pm 整理之前出结果；在 Actions 页面点 *Run workflow* 可以手动多跑一次。
- **查哪些公司**：见 `companies.yaml`，可以随时增删。
- **怎么查**：只用各公司招聘系统公开的查询接口（Workday / Greenhouse / Lever / Oracle）；Apple 读官网公开页面里自带的岗位数据（搜索页 + 每个岗位的详情页）。每个网站都先读 robots.txt，不允许的地方一律跳过；每次请求之间会停顿。网站要求做浏览器验证时（Workday 从 2026 年 11 月中旬开始常这样），脚本当天就不再访问，也不尝试绕过，在 `health.json` 里记成 `needs_browser`，改由浏览器扫描来看。
- **结果在哪**：`data/` 文件夹
  - `summary.md`：当天概况（先看这个）
  - `new_jobs.json`：今天第一次出现的岗位
  - `closed_jobs.json`：之前开着、今天下架的岗位
  - `open_jobs.json`：今天所有开着的匹配岗位
  - `health.json`：每家公司这次有没有查成功（`ok` 查到了；`needs_browser` 要用浏览器看；`error` 出错）
  - `wide_jobs.json`：另一份更宽的名单，只收德州和南加州的 RF、验证、表征、测试、产品和应用工程岗位
- **之后**：每天 5:40 pm，Claude 读取这些结果，核对 JD、分档，写进 Notion 的「岗位雷达」表。
