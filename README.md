# 活动合照遮挡裁图服务

FastAPI + Pillow + SQLite。上传 PNG 活动合照，按**原图像素坐标**画不透明遮挡框盖住人脸，
再提交裁切框与输出尺寸，生成横幅 / 缩略图 PNG 下载链接。补画遮挡框后，受影响的旧裁图链接自动停用。

## 业务规则

1. **坐标全部基于原图像素**：遮挡框、裁切框的 `x/y/width/height` 都是原图坐标系，与输出尺寸无关。
2. **遮挡是不透明纯色块**：`ImageDraw.rectangle` 实心填充（alpha=255），颜色 `#RRGGBB`，缺省黑色。
3. **出图顺序固定**：先把当前全部遮挡框画到原图上 → 再按裁切框裁 → 再 LANCZOS 缩放到输出尺寸 → 存 PNG。
   因此**裁切边缘只留下一部分人脸（遮挡框比裁切框宽）时，框内像素在缩放前已被色块覆盖**，不会有原始像素泄漏。
4. **补画遮挡框的停用判定**：计算新框中「原先没被任何旧遮挡框盖住的像素」（掩膜相减）。
   - 某张 active 旧裁图的裁切区域只要与这些新像素有交集 → 下载链接停用，下载返回 `410 Gone`；
   - 与新像素不相交（完全没被新框碰到、或新框在它区域内只是重复盖旧像素）→ 照常 `200` 下载；
   - 停用记录写入 `crops.deactivated_at / deactivate_reason`，文件保留在磁盘但不再可下载。
5. **新裁图始终对齐当前全部遮挡框**：出图时实时重绘遮挡，不依赖历史裁图。

## 接口（详见 `/docs` Swagger UI）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/images` | multipart 上传 PNG（Pillow 校验真实格式），返回图片 id 与原图像素尺寸 |
| POST | `/images/{image_id}/occlusions` | 按原图像素补画一个遮挡框；返回新盖住像素数与本次停用的裁图 id 列表 |
| GET  | `/images/{image_id}/occlusions` | 查看当前全部遮挡框 |
| POST | `/images/{image_id}/crops` | 提交裁切框 + `out_width/out_height`，生成 PNG，返回下载链接 |
| GET  | `/images/{image_id}/crops` | 该图全部裁图（含已停用状态） |
| GET  | `/crops/{crop_id}` | 单张裁图元数据与状态 |
| GET  | `/crops/{crop_id}/download` | 下载 PNG；已停用返回 `410`，body 含停用时间与原因 |
| GET  | `/health` | 健康检查（compose healthcheck 用） |

### 典型流程（`/docs` 里可直接试）

1. `POST /images` 传 PNG，记下返回的 `id`；
2. `POST /images/{id}/occlusions` 填人脸框原图像素坐标（可反复补画）；
3. `POST /images/{id}/crops` 填裁切框与输出尺寸，拿 `download_url`；
4. `GET /crops/{crop_id}/download` 下载；补画遮挡后再下载受影响的旧链接会得到 `410`。

## Docker Compose 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

SQLite 库、原图、裁图都放在命名卷 `crop-data`（容器内 `/data`，可用环境变量 `APP_DATA_DIR` 改）。

## 本地开发运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 本机若没有 pip，可先用 get-pip.py 装进 venv
.venv/bin/pip install -r requirements-dev.txt
APP_DATA_DIR=./data .venv/bin/uvicorn app.main:app --reload
```

## 数据模型（SQLite，WAL 模式）

- `images(id, filename, width, height, created_at)`
- `image_keys(image_id, image_key)`：图片的整数键，空间索引用（旧卷启动时自动回填）
- `occlusions(id, image_id, x, y, width, height, color, created_at)`
- `crops(id, image_id, 裁切框4字段, out_width, out_height, file_path, active, deactivated_at, deactivate_reason, created_at, crop_key)`
- 空间索引（启动时自动建；旧卷回填）：
  - `occlusion_boxes` / `crop_boxes`：`rtree_i32` 虚表，维度为“图片整数键 + 框边界”，
    按“哪张合照 + 哪个区域”同时收紧；
  - SQLite 未编译 RTree 时退回表达式索引 `idx_occlusions_region` / `idx_crops_region_active`
    （`image_id, x, x+width, y, y+height`，裁图索引带 `WHERE active = 1`）。
  - 补框只查询与新框相交的旧遮挡框和在用裁图；索引与业务写入同事务，新登记裁图从下一次补框起生效。

写操作（补遮挡 + 停用旧裁图、出图 + 登记）在进程内写锁下走单事务，保证原子性；
每个请求一条 SQLite 连接（`check_same_thread=False`，适配 FastAPI 同步路由线程池）。

### 补框计算范围

- 新盖住像素掩膜**只分配新框大小**（宽 x 高），不再按整张原图分配；
- 旧遮挡框只把与新框相交的部分画进掩膜，多处重叠只扣一次；
- 新框与所有旧框都不相交时直接返回“整框都是新像素”，不分配掩膜。

## 自测

```bash
.venv/bin/python -m pytest tests/ -q
```

- `tests/test_upload_validation.py`：PNG 校验、伪装 content-type 拒绝、框越界 / 颜色非法 / 404。
- `tests/test_crop_pipeline.py`：输出尺寸、不透明色块、**裁切边缘半张脸先盖后缩**、框外遮挡不串图、多框叠加。
- `tests/test_occlusion_lifecycle.py`：补画只停用受影响裁图、重复覆盖旧像素不停用、部分重叠仅新像素触发、
  边缘相交停用、`410` 响应体、停用后重出图可用、列表状态。
- `tests/test_occlusion_region_index.py`：旧框重叠只扣一次、区域查询（RTree / 表达式索引两条路径）、
  别张合照记录隔离、新裁图从下一次补框起参与、旧卷升级回填、补框失败回滚与重试计数。
- `tests/manual/bench_region_query.py`：**区域查询开销对比**（旧实现 vs 新实现，本图/别图记录量三档）。
- `tests/manual/`：生成模拟合照的脚本与对运行中服务的端到端冒烟脚本（httpx + 像素断言 + 图片目检）。

### 实测结果（本机，Python 3.12 / SQLite 3.40.1，4000x3000 原图，新框 400x300）

`tests/manual/bench_region_query.py`（不含 HTTP 与服务框架开销，取 10 次中位数）：

| 场景 | 旧实现 | 新实现 | 提速 |
| --- | --- | --- | --- |
| 本图无远处记录（基线） | 1655.7 ms | 1.59 ms | ~1041x |
| 本图 20000 条远处记录（旧遮挡 10000 / 在用裁图 10050） | 1902.7 ms | 1.62 ms | ~1174x |
| 其他合照 20000 条记录、本图无远处记录 | 1627.0 ms | 1.64 ms | ~995x |

- 旧实现的耗时几乎不随记录数变化，是因为瓶颈是“整图 4000x3000 掩膜 + 全量取回”；
  新实现两档均为 ~1.6 ms，且别张合照的记录量不影响本图。
- 单独压测区域查询（100000 条同图记录）：RTree ~12.5 ms/次，表达式索引 ~27.1 ms/次（Web 请求另有开销，
  但都只与相交记录数相关）。
- 补框失败重试（`POST /occlusions` 触发数据库错误）：返回 500；遮挡记录数不变、旧裁图仍 `200`；
  去掉故障后重试同一框，新盖像素按“失败那次未生效”计算（400 像素），旧裁图转为 `410`；
  再重试同一框得 0 新像素、不再重复停用。
- 旧数据卷升级（旧版 schema + 无 `image_keys` / 无空间索引）：启动后自动补 `crop_key` 与空间索引回填，
  按区域查旧框与旧裁图正常；补框计数与升级前逻辑一致；升级后新登记的裁图从下一次补框起参与判断。

## 已知边界 / 未完成项

- 运行环境没有可用的 Docker 守护进程 / 用户命名空间（`docker` 与 rootless 均无法启动），
  **compose 只做了 `docker compose config` 静态校验与等价目录布局的 uvicorn 实跑，未实际 `docker compose up`**。
- RTree 索引表的 `id` 依赖 `occlusions.id`（AUTOINCREMENT）与 `crops.crop_key`（登记时的 rowid）；
  启动时会核对行数，不一致则整体重建。运行中不提供删除 / VACUUM 接口，若外部直接改库需重启或手动重建。
- 未做用户鉴权 / 多租户隔离，下载链接是可猜测的随机 id（知道 id 即可下载）。
- 未限制上传文件大小与并发数；超大图依赖 `MAX_OUTPUT_DIM`（单边 10000px）兜底输出尺寸。
- 遮挡框只支持矩形纯色块，不支持多边形 / 马赛克 / 模糊。
- 停用的裁图文件不会自动删除（保留审计痕迹），也没有垃圾回收与分页接口。
