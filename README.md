# Siril Meteor Monitor

从 Siril 打开的单帧图像或序列中筛选流星轨迹。能够很好地对抗天光渐变、感光不均、噪声、位移、镜头畸变等问题。

- 当前最新版本：**v0.5.2**

---

## 运行环境

- Siril >= `1.3.6`
- opencv-python >= `5.0.0`
- astropy
- pillow-jxl-plugin

版本基线：Siril 1.4.4 / opencv 5.0.0 / tkinter 8.6。

## 部署插件

1. 克隆本仓库到你喜欢的位置。
2. 把 `MeteorMonitor.py` 复制到 Siril 脚本目录。
3. 在 Siril 脚本目录内新建 `MeteorMonitor.path`，用记事本打开，在一行内写入仓库绝对路径。
4. 在 Siril 里执行 `reloadscripts`（或重启），脚本菜单里出现 `MeteorMonitor.py`。

---

## 用法

打开 Siril，加载一个序列或一张图，从脚本菜单运行。插件只处理 Siril 当前打开的帧或序列。CSV 导出写到 Siril 的工作目录；“导出到序列”生成的新序列和 `.smm` 缓存放在序列（或那张图）旁边。

### 参数

按窗口从上到下：

| 控件 | 做什么 | 什么时候动它 |
|---|---|---|
| **最短长度 px** | 短于它的线段不报。 | 画面里有亮星拖出的短星痕时调大；只找很短的流星时调小。 |
| **积分 SNR** | 轨迹越亮、越长，分越高；低于它的不报。 | 几乎不用动。漏掉暗流星就调低，噪声候选变多就调高。 |
| **最大弯曲 %** | 矢高 / 弦长。弯过这个数的不是流星，是镜头畸变或别的什么东西。 | 鱼眼镜头的火流星调到 5–6；普通广角不动。 |
| **地景平移 px** | 赤道仪跟踪时地景逐帧漂移。相邻两帧里，同一条线按这个距离对上就判为地景。 | 有赤道仪且画面含地景才需要。读到 FITS 头时会自动填入；固定三脚架保持 0。 |
| **检测算法** | `Hough`：抗亮星、地景干扰，误报低。`Radon`：找更暗的轨迹，误报多。 | 先用 `Hough`。确认有暗流星没找到，再换 `Radon` 复扫一遍。 |
| **背景插值** | 扣背景时怎么把背景模型放大回原图。 | 画面里有火流星或大面积亮斑时选 `3×3中值+双三次`，其余保持默认。 |
| **序列过滤 → 应用到序列** | 只对连续拍摄的序列有意义。不勾选时扫描只处理 Siril 当前显示的那一帧；勾选后扫描整个序列，右侧出现序列前缀，扫描完成后底部的“导出到序列”按钮变为可用，见下。 | 序列就勾上。 |

### 序列过滤

**扫描范围由“应用到序列”决定**：不勾选时即使 Siril 里加载着序列，点“开始扫描”也只检测当前显示的那一帧（表格“所在帧”显示它的编号）；勾选后才扫描整个序列并做下面的时序过滤。

单帧上，屋顶反光边、激光束、卫星和流星是同一种东西：细、直、连续的亮线。能把它们分开的只有时间。勾选**应用到序列**后，插件只比较**相邻两帧**，分两步：

1. **先剔静止**：同一条线在相邻帧同一位置同样亮，是地景、屋顶反光边或激光束。
2. **再剔连续轨迹**：沿着这条线的方向，在相邻帧里找到了接续的新段，是卫星、飞机或飞鸟。

两步剩下的就是流星。被剔除的行保留在表格里，灰色、默认不勾选，随时可以勾回。

扫描结束不会动任何文件。确认过表格、勾好要保留的行之后，点底部的“导出到序列”，插件做两件事：

1. 把勾着的帧整理成一个新序列，规则与 Siril 自带的序列处理一致：新序列名是**序列前缀 + 原序列名**，前缀在勾选后出现在右侧，默认 `meteor_`。类型与原序列相同——FITS 图像序列还是 FITS 图像序列，FITSEQ 还是 FITSEQ，SER 还是 SER——帧的相对顺序不变，不含无流星的帧。
2. 把本次检测结果写成 `<原序列名>.smm`，放在序列旁边（单帧则是 `<文件名>.smm`；FITSEQ 见下）。里面记着每一帧的候选、当时用的参数，以及每个帧文件的大小和修改时间。

同名输出会先删掉再重写，所以用同一个前缀重扫，不会留下上一次多出来的残帧；换前缀则是另存一份，旧的那份不动。Siril 组成序列至少要两帧，勾着的帧不足两帧时不会新建。新序列建好后直接在 Siril 里加载。

### 结果缓存 `.smm`

`.smm` 只在导出时写盘：整段序列的“导出到序列”，或单帧的“导出勾选项…”。没导出过的扫描结果只留在内存里，关窗口就没了。整段序列扫描（勾选“应用到序列”）的缓存叫 `<序列名>.smm`；单帧扫描的缓存叫 `<该帧文件名>.smm`——包括没勾选“应用到序列”时扫的那一帧，同一个文件单独打开时共用这份缓存。两种名字互不混用，只扫一帧不会覆盖整段序列的缓存。有了缓存，下一次点“刷新”或“开始扫描”时，插件会先在帧文件所在目录里找对应的 `.smm`：找到、且每一帧的大小和修改时间都没变，就直接把里面的结果填进表格，不再逐帧检测——600 帧的序列几秒就回来。状态栏会写明“已加载缓存，未重新检测”。

它不会把过期结果当成真的：任何一帧被改过、增删过帧、或者缓存是单帧模式扫的而现在勾了“应用到序列”（序列过滤要用相邻帧的残差，文件里没有），都会重新检测，状态栏末尾注明原因。

“清理缓存”按钮删的就是当前序列（或单帧）的 `.smm`，删之前会列出来确认。没导出过就没有缓存，按钮是灰的。

### FITSEQ（单文件序列）

Siril 的 FITSEQ 把整段序列装在一个文件里（每帧一个 HDU，第 1 帧未压缩，第 2 帧起 RICE 压缩），扩展名 `.fit` / `.fits` / `.fts` / `.fit.fz` 等。插件直接按帧号从容器读，不再拿 Siril 合成的帧文件名（`avitest_1238.fit.fz` 这种磁盘上不存在的名字）去打开：

- 目标栏显示 `avitest.fit.fz · 第 1239 帧`。表格“文件”列取该帧 HDU 头里的 `FILENAME`（当初单独保存时的文件名，如 `20220928170759+1.0h_01239.fit`）；头里没有就写 `<容器名> #<帧号>`。帧读取失败时错误前缀同样用这个显示名。
- 整段序列扫描（勾选“应用到序列”）的缓存是 `<序列名>.smm`，导出到序列生成同类型的 `<前缀><容器名>`（如 `meteor_avitest.fit.fz` + `meteor_avitest.seq`），只含勾选的帧。
- 单帧扫描（不勾选）的缓存名是 `<容器基名>_<帧号 4 位>.smm`，如 `avitest_0004.smm`（第 4 帧），不会和整段序列缓存混用。
- 帧没有独立文件，不能在 Siril 里用 `load` 单独打开；点表格行时若 Siril 不在那一帧，和其他序列帧一样提示你切过去再框选。
- 缓存只按容器文件校验：容器大小或修改时间变了就重扫；FITSEQ 不存逐帧签名（3.6 万帧会撑爆 JSON）。
- `BITPIX=8` 的 FITSEQ（例如由 8 位图像转成的）会提示“8 位”噪声模型失配，结果仅供参考；坏掉的压缩帧只报那一帧读取失败，其余帧照常。

### 结果表

按窗口从上到下：

- 表格上方的三个图标按钮：全部不选、全部勾选、反转选中。前两个会先弹确认。
- “显示剔除项”开关控制被剔除的行是否可见；“仅选通过项”只勾选通过序列过滤的行。
- “所在帧”列：这条候选在第几帧，编号与 Siril 帧列表一致（从 1 起）。序列里扫描时（含未勾选“应用到序列”、只扫当前帧时）显示帧号；单独打开一张图时这列是空的。
- 点击某一行（勾选框以外的任意位置）：在 Siril 主视口框出这条候选，同帧其它勾着的候选一并画到叠加层上，点中的那条是红色。单帧图像会先在 Siril 里打开再框选。
- 序列里不在当前帧的候选：Siril 1.4.4 没有让已加载序列跳到另一帧的命令，而用 `load` 打开某一帧会把整个序列卸掉，所以插件不替你切帧——状态栏提示这条候选在第几帧，你在 Siril 的帧滑块或帧列表里切过去，框会自动画出。
- “叠加勾选候选”：把勾选的候选画在 Siril 的叠加层上，不写文件。
- “导出勾选项…”：把勾选的行写成 CSV 和 JSON，写到 Siril 的工作目录，文件名 `meteor_candidates.csv`。重名自动加 `_1`、`_2`。同时把本次检测结果存为帧旁边的 `<文件名>.smm`（FITSEQ 帧则是 `<容器基名>_<帧号>.smm`）。

只对线性原始帧有效；8 位成品图上会多出噪声候选。

### 支持的图像格式

Siril 能打开的单帧图像和序列，插件都能读：FITS（`.fit` / `.fits` / `.fts`，含压缩的 `.fit.fz` 和 FITSEQ 单文件序列）、BMP、JPEG（`.jpg` / `.jpeg`）、JPEG XL（`.jxl`）、PNG、TIFF（`.tif` / `.tiff`）和 Netpbm（`.ppm` / `.pnm` / `.pgm`）。

- FITS 直接按头读取（压缩 FITS 与 FITSEQ 走 astropy）；其余格式先由 OpenCV 解码，解码失败再交给 Pillow（JPEG XL 走这条路）。
- 多通道图像（RGB / RGBA）取通道均值，透明通道忽略；序列逐帧读取，帧文件名由 Siril 给出。
- 8 位位图（JPEG / PNG / BMP / 8 位 Netpbm 等）会有“8 位”警告：量化与 JPEG 压缩失真让噪声模型失配，结果仅供参考。
- SER 序列没有逐帧文件，仍按帧从 Siril 取像素（像素模式）。

---

## 开发者

检测核心 `meteor_scan.py` 不依赖 Siril，可以脱离 Siril 直接运行，用于改动核心后跑回归测试
（`tools/regress_trails.py`，留在本地不入库）。它不是无头版 Siril，也不是面向用户的第二种
运行方式——插件窗口是唯一的前端。

```bash
python meteor_scan.py scan     <目录>/lights --annotate 10
python meteor_scan.py scan     <目录>/nightscape --sequence
python meteor_scan.py transient <目录>/lights --group 20
python meteor_scan.py selftest <目录>/lights/Light_0001.fit --seed 3 --count 24
python meteor_scan.py selftest <目录>/lights/Light_0001.fit --efficiency --per-mag 20
```

- `scan`：逐帧检测，加 `--sequence` 做时序过滤，`--shift <px>` 设地景平移，结果写到 `results.csv`。
- `transient`：按组做中值堆栈再找残差，较慢，用来交叉验证“什么都没找到”。
- `selftest`：往一张真实原图的副本里逐条注入合成流星，跑完整检测流水线，证明检测器对**你的**数据有反应。每条流星的位置、方向、长度（150–900 px）、星等随机；星等分三档各抽一次——亮星 1.5–2.5 等、中间 2.5–3.5 等、暗星 3.5–6.5 等——所以不管这张图能拍到多暗，三档的样本数都一样。宽度不是随机数，见下面的宽度模型。**亮星档全部检出才 PASS**；中间档是检出率的断崖（8 位视频上一等之内从约 90% 掉到 10%），只报告不判死；暗星档通常在这张图能拍的以下，同样只报告。`--seed` 复现同一组抽样，`--count` 控制总条数（默认 12）。
- `selftest --efficiency`：把星等固定在 1.0 到 5.0 等共 9 档，每档抽 `--per-mag` 条（默认 40），画出这张图上的检出效率曲线。恒返回 0，它是测量不是测试。720p 帧约 1 s/条，16 MP 帧约 8 s/条。

#### 合成流星的宽度与亮度

流星的**亮度**按星等换算：星等每差 1 等，脊线幅度差 10^0.4 = 2.512 倍。3.0 等钉在 8σ/像素——这是在 1280×720 的 8 位视频帧上用标准预设实测的平线检出下限。沿轨迹的光变是中间亮、两端暗：中段平顶，两端各 25% 的长度内线性衰减到 60%。

流星的**宽度**不随亮度变。流星发光柱的初始半径由**高度**（大气密度）和**速度**决定，Ceplecha 等（1998）给出 r₀ ∝ ρ_air^−0.25 · v^0.6；Stokan 等（2013）用窄视场相机直接测出暗流星的光学宽度随大气密度反比变化；Kaiser 等（2005）对 +9 等的暗流星多数只得到 1 m 以下的上限。取 Baggaley 的初始半径公式（Kaiser 等 2005 转引），100 km、40 km/s 处 r₀ ≈ 0.95 m。本模型按此抽高度（80–115 km）和速度（11–72 km/s），算出 r₀ 在 0.2–2.4 m 之间，再和 PSF 按平方和合成：

```
FWHM = sqrt(PSF² + (2.355 · r₀ / m_per_px)²)
```

23 mm 镜头配 4.77 µm 像素，100 km 处每像素 43 m，PSF 约 5 px（≈ 215 m）。r₀ 最大 2.4 m 时贡献 0.13 px，FWHM 从 5.000 变到 5.002。**结论是常规流星的像面宽度就是 PSF**——这和 9 张真流星图层上 11 条实测轨迹全部 2.5 binned px、亮度跨 2.7–33σ 的结果一致。宽度公式保留在代码里是为了物理自洽、也是以后给火流星建模的入口，但它对这里的测试结果没有可见影响。本模型的高度上限设在 115 km：Stokan 等（2013）在 110 km 以上测到过宽至 100 m 的轨迹（那还是 +3 等的暗流星，宽度随大气密度反比增长），那一段已超出 ρ^−0.25 的适用范围，也不在本模型抽的星等档内。

| 文件 | 说明 |
|---|---|
| `meteor_scan.py` | 检测核心：背景模型、Hough 播种、各项门槛、时序过滤 |
| `arcmeasure.py` | 沿候选山脊爬行并拟合抛物线 / 几何圆 |
| `sirilui.py` | 插件窗口的深色主题与自绘滑块、进度条 |
| `docs/autocalc.md` | 从焦距 / WCS 自动算参数的评估 |

`Radon` 模式的实现要点：FRT 跳过单像素硬阈值，直接在图像空间沿全部方向做线段积分，能找到
1σ–2σ 的极暗细丝轨迹；但它沿整条直线累加灰度，对未遮蔽的亮星和亮地景高度敏感，所以默认
保持 `Hough`。FRT 落地前先屏蔽孤立亮星与过曝亮斑，候选仍走现有的门槛和两阶段时序过滤。

### 弯曲的轨迹

流星轨迹在正交坐标系中近似是一条直线，相机到每一点的视线都落在同一个平面里，所以整条轨迹在天球上是一段**大圆弧**。它在像面上长什么样只由镜头投影决定，与焦距无关：针孔投影成直线，鱼眼投影成圆弧；而过光轴的大圆在鱼眼上仍是直线。

![流星轨迹是圆弧：像面形状由镜头投影决定，与焦距无关](docs/geo_circle_readme.svg)

<details>
<summary>完整推导与数值验证</summary>

![广角 / 鱼眼下流星轨迹能否按圆拟合](docs/geo_circle.svg)

</details>

## 参考文献

1. Bertin, E., & Arnouts, S. (1996). SExtractor: Software for source extraction. *A&AS*, 117(2), 393–404. https://doi.org/10.1051/aas:1996164
1. Rousseeuw, P. J., & Croux, C. (1993). Alternatives to the Median Absolute Deviation. *JASA*, 88(424), 1273–1283. https://doi.org/10.1080/01621459.1993.10476408
1. Duda, R. O., & Hart, P. E. (1972). Use of the Hough transformation to detect lines and curves in pictures. *Communications of the ACM*, 15(1), 11–15. https://doi.org/10.1145/361237.361242
1. Matas, J., Galambos, C., & Kittler, J. (2000). Robust detection of lines using the progressive probabilistic Hough transform. *CVIU*, 78(1), 119–137. https://doi.org/10.1006/cviu.1999.0831
1. Gural, P. S. (2008). Algorithms and software for meteor detection. *Earth, Moon, and Planets*, 102, 269–275. https://doi.org/10.1007/s11038-007-9161-7
1. Towner, M. C., Cupák, M., Deshayes, J., et al. (2020). Fireball streak detection with minimal CPU processing requirements. *PASA*, 37, e008. https://doi.org/10.1017/pasa.2019.48
1. Nir, G., Zackay, B., & Ofek, E. O. (2018). Optimal and efficient streak detection in astronomical images. *The Astronomical Journal*, 156(5), 229. https://doi.org/10.3847/1538-3881/aaddff
1. Ceplecha, Z., Borovička, J., Elford, W. G., ReVelle, D. O., Hawkes, R. L., Porubčan, V., & Šimek, M. (1998). Meteor phenomena and bodies. *Space Science Reviews*, 84(3–4), 327–471. https://doi.org/10.1023/A:1005069928850
1. Stokan, E., Campbell-Brown, M. D., Brown, P. G., Hawkes, R. L., Doubova, M., & Weryk, R. J. (2013). Optical trail widths of faint meteors observed with the Canadian Automated Meteor Observatory. *Monthly Notices of the Royal Astronomical Society*, 433(2), 962–975. https://doi.org/10.1093/mnras/stt779
1. Kaiser, N., Brown, P., & Hawkes, R. L. (2005). Optical trail width measurements of faint meteors. *Earth, Moon, and Planets*, 95(1–4), 579–586. https://doi.org/10.1007/s11038-005-9024-z
1. Koten, P., Borovička, J., Spurný, P., Betlem, H., & Evans, S. (2004). Atmospheric trajectories and light curves of shower meteors. *Astronomy & Astrophysics*, 428(2), 683–690. https://doi.org/10.1051/0004-6361:20041485

---

## 许可证

GPL-3.0-or-later，全文见 `LICENSE`。
