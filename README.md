# 油墨研磨配色台（inkgrind）

**所属领域**：应用开发 · 全栈  
**端口**：13511  

研磨批次以看板四列流转：研磨中 → 待色样比对 → 已锁定配方 → 可调度。主界面为 Kanban 卡片 + 右侧详情抽屉（非侧栏向导、非 MES 大表）。

## 技术栈

- 后端：FastAPI，扁平模块 `lot_board.py`、`kettle_ops.py`、`color_lab.py`、`viscosity_desk.py`、`dispatch_desk.py`、`wash_gate.py`、`auth_session.py`、`sqlite_boot.py`
- 前端：Vue 3（CDN）+ 暖色油墨主题
- 数据：SQLite 文件库 + `fixtures/seed_board.json`

## 登录

- 账号：`mixer01`
- 密码：`mixer01`

## 本地开发

```bash
cd projects/33-inkgrind
pip install -r requirements.txt
uvicorn backend.main:app --reload --port 13511
```

浏览器打开 http://127.0.0.1:13723

## 测试

```bash
pytest -q
```

### inkgrind-13 · 双路抢研磨釜占用（二号釜）

一釜一张正式牌，第二张只能排队（乙）或整笔回滚（甲），两套发牌口径严格分离、不得混用：

- `tests/ig_f13_kettle_claim_jia.py`：甲口径——发牌与釜况同一数据库事务，落败工票 409 回滚、牌匣零牌行、正式占用行零改；含投料口原子性与清洗闸拦牌。
- `tests/ig_f13_board_dual_yi.py`：乙口径——落败工票只留 `shadow` 影子排队条（202），胜出者为唯一 `effective` 牌；研磨看板 `kettle_occupancy` 只亮一格；释放后队首影子原子升正。
- `tests/ig_f13_claim_race.py`：进程内拉起真实 uvicorn，两线程 Barrier 并发同抢二号釜，jia/yi 各起全新库验证。

```bash
pytest tests/ig_f13_kettle_claim_jia.py tests/ig_f13_board_dual_yi.py tests/ig_f13_claim_race.py -v
```

并发双请求决斗脚本（先启动服务，默认打 http://127.0.0.1:13511）：

```bash
uvicorn backend.main:app --port 13511
python race_ig_f13_claim_duel.py --policy yi   # 乙：胜者唯一牌，败者影子排队
python race_ig_f13_claim_duel.py --policy jia  # 甲：败者事务回滚
```

脚本以 `mixer01/mixer01`（研磨员一号）与 `mixer02/mixer02`（研磨员二号）两张工票并发抢二号釜，
输出牌匣、看板亮格、调度队列三处裁决，全部符合口径时退出码 0；决斗前会自动释放旧牌链，可重复运行。

五页对照二号釜：分散釜页「牌匣」（`GET /api/kettles/2/claims`）、研磨看板「分散釜占用格」
（`GET /api/board` 的 `kettle_occupancy`）、调度队列（`GET /api/dispatch/queue`，影子条不混入）、
色样实验室「各工票色样卡」（`GET /api/lab/swatches`，每牌一卡）、登录页两个工票身份。

## 容器

```bash
docker compose up -d --build
```

服务监听 http://localhost:13511

## 裁切口

见 [CUTS.md](./CUTS.md)。