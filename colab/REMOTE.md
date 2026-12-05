# 手机用 Colab 超分公开漫画

手机上的 ComicReadScript 会提交当前阅读页的章节链接、页序号和目录总页数。Colab 复用现有章节解析器下载这张原图，把 2× 成品作为无损 WebP 回传。默认先去伪影、再去网点、最后放大。首轮预热完成后再接单，运行时存活期间保留模型进程。

## 首次设置接力服务

1. 在自己的 Google 账号中创建独立 Apps Script 项目，把 `ComicReadRelay.gs` 的完整内容复制到 `Code.gs`。在「项目设置」开启显示 `appsscript.json`，用下面的权限清单替换它。接力只获得其创建的 Drive 文件的权限。[打开 Apps Script](https://script.google.com/home) · [接力代码](https://raw.githubusercontent.com/dahaox3/OpenComic/copymanga-comments/colab/ComicReadRelay.gs) · [权限清单](https://raw.githubusercontent.com/dahaox3/OpenComic/copymanga-comments/colab/ComicReadRelay.manifest.json)
2. 在编辑器上方选择并运行 `initializeComicReadRelay`，按提示授权。它会建立私有的 `ComicRead Colab 临时任务` Drive 文件夹，以及两个随机令牌。在「项目设置 → 脚本属性」中查看 `COMICREAD_MOBILE_TOKEN` 和 `COMICREAD_WORKER_TOKEN`。
3. 选择「部署 → 新建部署 → 网页应用」，执行身份用「我」，允许访问的用户选「任何人」。复制部署所得的 `https://script.google.com/macros/s/…/exec` 地址。接力接口根据角色验证令牌，两个令牌请各自保管。[Google 的网页应用部署说明](https://developers.google.com/apps-script/guides/web)

## 启动 Colab 和手机阅读器

1. 打开远程超分笔记本并连接 NVIDIA GPU。运行①准备 OpenComic 和章节浏览器。把工作令牌存为同名的 Colab 密钥，或者在②的隐藏输入提示中粘贴。[在 Colab 打开笔记本](https://colab.research.google.com/github/dahaox3/OpenComic/blob/copymanga-comments/colab/OpenComic-ComicRead-Remote.ipynb)
2. 在②填入 `/exec` 地址，运行并等到「GPU 已就绪」。填错令牌时，可以在同一格重新粘贴，或者直接回车结束②。默认切块 512、TTA 关闭、保留大网点开启。保持这一格运行，或者使用账号支持的 Colab 后台执行。
3. 手机上更新 ComicReadScript。在「阅读器设置 → 图像识别 → 超分后端 → chaiNNer 超分」填入同一个 `/exec` 地址和**手机令牌**，点「测试连接」，再打开工具栏的超分开关。[安装或更新油猴脚本](https://raw.githubusercontent.com/dahaox3/ComicReadScript/chainner-upscale/ComicRead.user.js)

适用于 Colab 可直接访问的公开章节。拷贝漫画会先读取页序再下载所需原图，其他站点走现有 ComicReadScript 适配器。章节解析后逐页取图，优先处理当前页。手机在线阅读时仍可正常显示原图，替换为收到的超分结果。当前显示译图时会保留该译图。

快速翻页时，离开阅读窗口的排队任务会取消。已经开始的旧页在当前模型步骤结束时停下，模型进程继续驻留。回看刚处理过的页会优先使用 Colab 内存中的成品，缓存上限为 48 MiB，切换运行时会重新填充。设置里的「清理磁盘缓存」也会清理接力与 Colab 内存中的成品。

成品临时存入接力的私有 Drive 文件夹。领结果后阅读器会结束该任务，接力将对应文件移到垃圾箱。离开页面的任务也会取消或过期。换运行时后，用原地址和工作令牌重新运行笔记本即可接回仍在队列里的任务。

## 会话与停止

模型加载好后，去伪影、去网点、掩膜和放大四个进程保持驻留。停止②会退出处理循环并释放 GPU 进程，再用 Colab 的连接菜单结束当前运行时。托管会话的后台执行和最长存活时间由 Colab 账号与额度决定，移动端远程使用请遵循 Colab 对托管运行时的使用条件。[Colab 的运行时与使用限制](https://research.google.com/colaboratory/faq.html)
