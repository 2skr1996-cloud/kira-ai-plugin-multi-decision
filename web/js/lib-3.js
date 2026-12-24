  var FILE_ICON = { zip: "🗜", rar: "🗜", "7z": "🗜", gz: "🗜", tar: "🗜",
                    pdf: "📕", doc: "📘", docx: "📘", xls: "📗", xlsx: "📗", ppt: "📙", pptx: "📙",
                    txt: "📄", log: "📄", dmp: "🧩", exe: "⚙", apk: "📦", iso: "💿",
                    mp4: "🎬", mov: "🎬", mp3: "🎵", wav: "🎵",
                    png: "🖼", jpg: "🖼", jpeg: "🖼", gif: "🖼", webp: "🖼" };
  // G5（v25）：插件 ID → 商店显示标题；由 /request、/window 返回的 plugin_titles 填充。
  var PM_PLUGIN_TITLES = Object.create(null);
  function rememberPluginTitles(map){
    if(!map || typeof map !== "object") return;
    Object.keys(map).forEach(function(k){
      var title = String(map[k] == null ? "" : map[k]).trim();
      var key = String(k || "").trim().toLowerCase();
      if(key && title) PM_PLUGIN_TITLES[key] = title;
    });
  }
  function segPluginTitle(raw){
    var s = String(raw == null ? "" : raw).trim();
    if(!s) return "";
    s = s.replace(/^\s*#{1,6}[ \t]+/, "").trim();
    var m = /^([^:\s]+)(?::\s*(.*))?$/.exec(s);
    if(!m) return s;
    var title = PM_PLUGIN_TITLES[String(m[1] || "").toLowerCase()];
    if(!title) return s;
    var suffix = String(m[2] || "").trim();
    return suffix ? title + " · " + suffix : title;
  }
  function fmtSize(n){
    n = Number(n) || 0;
    if(n <= 0) return "";
    var u = ["B", "KB", "MB", "GB", "TB"], i = 0;
    while(n >= 1024 && i < u.length - 1){ n = n / 1024; i++; }
    var v = (i === 0) ? String(Math.round(n)) : n.toFixed(n >= 100 ? 0 : (n >= 10 ? 1 : 2));
    return v + " " + u[i];
  }
  function fileExt(name){
    var mm = String(name || "").match(/\.([A-Za-z0-9]{1,8})$/);
    return mm ? mm[1].toLowerCase() : "";
  }
  function fileHtml(f){
    if(!f || !f.name) return "";
    var ext = fileExt(f.name);
    var ic = FILE_ICON[ext] || (String(f.kind || "").indexOf("archive") >= 0 ? "🗜" : "📄");
    var size = fmtSize(f.size);
    // v4.22（用户 m21783）：文件消息画成 QQ 那样的文件卡——图标 + 文件名 + 大小。
    // 路径不露在正文，也不挂悬停。
    return "<div class='fcard'>" +
           "<span class='fico' aria-hidden='true'>" + esc(ic) + "</span>" +
           "<span class='fmain'><span class='fname'>" + esc(f.name) + "</span>" +
           (size ? "<span class='fsub'>" + esc(size) + "</span>" : "") +
           "</span></div>";
  }
  // v4.22：一条消息里可能叠着好几个文件（合并发送），后端把文件名/大小挂在 m.files 上；
  // 上下文正文里仍然是 [文件]，缓存前缀一个字节都没动。
  function filesHtml(list){
    if(!list || !list.length) return "";
    var out = "";
    list.forEach(function(f){
      if(f && f.name) out += fileHtml({ name: f.name, size: f.size, kind: f.kind });
    });
    return out ? "<div class='fcards'>" + out + "</div>" : "";
  }
  // 别人的表情 / 图片：后端收到消息就存了一份到 data/session_media（v2.60），
  // 这里按 path 走插件的 /media 接口取二进制。没有 media 就是没图，不猜。
  // 对照档要的是「模型看到的那段文字」，图片本身不占版面（用户 m29886）。
  // 原文档的 [图片] 由 rawParts 给，这里只管美化档。
  // 缩略图行：转发卡内部和正文外面都复用它。后端现在给三种形状——
  //   {path} 走插件的 /media；{url} 是 http 链接或 data URL，直接当 src；
  //   {missing:1} 说明原图已被框架清理、插件也没留到副本，画占位，别画裂图。
  // 与 thumbsHtml 一致：缺失图会画占位，无地址且未标缺失的空项不算已显示。
  function renderedThumbCount(list){
    return (Array.isArray(list) ? list : []).filter(function(it){
      var obj = (typeof it === "string") ? { path: it } : (it || {});
      return !!(obj.missing || obj.path || obj.url);
    }).length;
  }
  function thumbsHtml(list, labels){
    if(!list || !list.length) return "";
    labels = Array.isArray(labels) ? labels : [];
    var out = "";
    // 用户 m02993 图11：图片有时突然不显示——那一次 /media 没取到（索引一时没命中、
    // 或缓存文件刚被裁掉），回来是 404/非图片，而这里原本只把 <img> 摘掉，页面上就剩
    // 一个空壳，而且同一个 src 不会再试。现在：第一次失败换 &r=<时间戳> 再要一遍
    // （破掉浏览器可能缓存的失败结果，也等于给后端一次自愈的机会）；第二次仍失败才
    // 收成占位，并且把 data-img / role 摘掉——不然点开大图还是一片空白。
    var onerr = " onerror=\"if(!this.getAttribute('data-retry')){this.setAttribute('data-retry','1');" +
                "var s=this.getAttribute('data-src')||this.src;" +
                "this.src=s+(s.indexOf('?')<0?'?':'&')+'r='+Date.now();return;}" +
                "var n=this.parentNode;n.className='thumb bad fr';" +
                "n.removeAttribute('data-img');n.removeAttribute('data-imgt');" +
                "n.setAttribute('role','img');n.removeAttribute('tabindex');" +
                "n.removeChild(this);\"";
    var lastGroup;
    list.forEach(function(it, ti){
      var obj = (typeof it === "string") ? { path: it } : (it || {});
      var p = obj.path || "", direct = obj.url || "";
      // 任务 m47425：连发合并成一条后，几条消息的图带各自的 group，换组时画一根竖向分割线。
      if(obj.group !== undefined && obj.group !== null && lastGroup !== undefined && obj.group !== lastGroup){
        out += "<span class='thumbsplit' aria-hidden='true'></span>";
      }
      if(obj.group !== undefined && obj.group !== null) lastGroup = obj.group;
      // 用户 m02993 图11：缺失占位没有 path，先判 missing 再判空，否则占位被吞。
      if(obj.missing){
        // 宿主源站就没下载下来的图（file_type=unavailable）不是被清理，文案分开。
        var un = obj.missing_kind === "unavailable";
        out += "<span class='thumb bad" + (un ? " un" : "") + "'" +
               (un ? " title='源站未提供这张图，不是被清理'" : "") + "></span>";
        return;
      }
      if(!p && !direct) return;
      var url = direct || (API + "/media?path=" + encodeURIComponent(p) + (ctxSid ? "&sid=" + encodeURIComponent(ctxSid) : ""));
      // 用户 m45240：连发折叠没进上下文的那几张，美化档也画出来，虚线描边并挂标签标明。
      var notctx = obj.notctx ? " notctx" : "";
      var badge = labels[ti] ? "<span class='tnum'>" + esc(labels[ti]) + "</span>" : "";
      // 用户 m03343 第 2 条：点图就地弹大图（data-img），不再 href 开新标签页；
      // data-imgt 给弹层做 title，也方便排查是哪张。
      out += "<span class='thumb" + notctx + "' role='button' tabindex='0' data-img='" + esc(url) + "' data-imgt='" + esc(p || direct) + "'" +
             "'>" +
             (notctx ? "<span class='notctxtag'>未进入上下文</span>" : "") +
             // decoding=async（用户 m11091 第 8 条）：原图动辄一两千像素，同步解码会
             // 卡在滚动那一帧上；交给浏览器在后台线程解
             "<img loading='lazy' decoding='async' data-src='" + esc(url) + "' src='" + esc(url) +
             "' alt='图片'" + onerr + ">" + badge + "</span>";
    });
    return out ? "<div class='thumbs'>" + out + "</div>" : "";
  }
  // 用户 m31711：插件补写的表情发送行，美化档要看到实际发出的那张图。
  // 记录里的「编号N」就是增强插件的表情编号，按它取图；老记录没存媒体也能补上。
  // 对照与原文不画图（mediaHtml 先按档位拦掉），编号缺失时仍只显示文字。
  var STICKER_IMAGE = "/api/plugin/kira-ai-plugin-sticker-plus/emojis/";
  // 本轮那条的正文就是标签；更早的历史消息存的是带标签的原文，编号在宿主回执里，
  // 两条路都认。没有回执（没真发出去）就返回空，不凭空造一张。
  // 历史消息存下来的是带包装的原文，标签前面还挂着时间与族名：
  //   [21:53] <msg>[樱井桃华] <text>[表情包] 编号40（…）</text></msg>
  //   [21:53] <msg>【樱井桃华】 <text>[表情包] 编号40（…）</text></msg>
  // 前缀（时间 / <msg> / [族名] 或【族名】 / <text>）全是可选的，所以裸的
  // 「[表情包] 编号40（…）」照样认；整条锚在开头，正文中间提到的一律不算。
  // group[1] 是干净的标签（[^<\n]* 把 </text></msg> 挡在外面），group[2] 是编号。
  var WRAPPED_STICKER_RE = /^\s*(?:\[\d{1,2}:\d{2}\]\s*)?(?:<msg\b[^>]*>\s*)?(?:(?:\[[^\]\n]{1,24}\]|【[^】\n]{1,24}】)\s*)?(?:<text\b[^>]*>\s*)?(\[表情包\]\s*编号\s*(\d+)[^<\n]*)/;
  function stickerIdOf(m){
    if(!m || (m.role && m.role !== "assistant")) return "";
    // 带包装的正文走 group[2]（编号），只有 1 个组的宿主回执走 group[1]。
    var hit = WRAPPED_STICKER_RE.exec(String(m.text || "")) ||
              /已随本条消息发送表情包：编号\s*(\d+)/.exec(String(m.raw || m.text || ""));
    return hit ? (hit[2] || hit[1]) : "";
  }
  function stickerFallbackText(m){
    // 与 stickerIdOf 同一条底线：用户消息里的「[表情包] 编号N」是正文，不是发送记录。
    if(!m || (m.role && m.role !== "assistant")) return "";
    // 带包装时同样只取干净的标签，别把 </text></msg> 端出去当兜底文字。
    var wrapped = WRAPPED_STICKER_RE.exec(String((m && (m.text || m.raw)) || ""));
    if(wrapped) return wrapped[1].trim();
    var label = /^\s*(\[表情包\][^\n]*)/.exec(String(m && m.text || ""));
    if(label) return label[1].trim();
    var ack = /已随本条消息发送表情包：\s*(编号\s*\d+（[^）]*）)/.exec(String((m && (m.raw || m.text)) || ""));
    return ack ? "[表情包] " + ack[1].trim() : "";
  }
  // 取图失败时把文字露出来，不留一个空占位（用户 m31711 要求美化只留图，但图没了得有话说）。
  function stickerThumbsHtml(m){
    var id = stickerIdOf(m);
    if(!id) return "";
    var url = STICKER_IMAGE + id + "/image";
    var fb = stickerFallbackText(m);
    var onerr = "onerror=\"if(!this.getAttribute('data-retry')){this.setAttribute('data-retry','1');" +
                "this.src=this.getAttribute('data-src')+'?r='+Date.now();return;}" +
                "var n=this.parentNode;n.className='thumb bad fr';n.removeAttribute('data-img');" +
                "n.removeAttribute('role');n.removeAttribute('tabindex');" +
                "var w=n.parentNode;if(w){var f=w.querySelector('.sticker-fb');if(f)f.hidden=false;}" +
                "n.removeChild(this);\"";
    return "<span class='sticker-wrap'><span class='thumb sticker' role='button' tabindex='0'" +
           " data-img='" + esc(url) + "' data-imgt='表情'>" +
           "<img loading='lazy' decoding='async' data-src='" + esc(url) + "' src='" + esc(url) +
           "' alt='表情' " + onerr + "></span>" +
           "<span class='sticker-fb' hidden>" + esc(fb || "表情发送失败") + "</span></span>";
  }
  function mediaHtml(m, mode){
    if(mode === "mixed" || mode === "raw") return "";
    return thumbsHtml(m && m.media) || stickerThumbsHtml(m);
  }
  // 用户本轮图1/图2：美化后的元素顺序要跟原文一致。
  // 以前图片统一堆在正文前面（引用 → @ → 图 → 文字），现在按正文里 [图片]
  // 占位出现的先后逐张插回去；占位数和图片数对不上就返回 null，调用方退回老排法
  // （认不准时宁可不动，别把别人的图挪错位置）。
  function planInlineMedia(text, media, mode){
    try{
      if(mode === "mixed" || mode === "raw") return null;
      if(!media || !media.length) return null;
      // Keep merged burst images on thumbsHtml so group dividers are preserved.
      if(media.some(function(it){ return it && it.group !== undefined && it.group !== null; })) return null;
      var re = /\[(?:Image attached|图片|表情|image)\]/gi;
      var hits = String(text || "").match(re);
      if(!hits || hits.length !== media.length) return null;
      return { parts: String(text || "").split(re), media: media.slice(0, media.length) };
    }catch(e){ return null; }
  }
  function renderInlineMedia(plan){
    var html = "", parts = (plan && plan.parts) || [], media = (plan && plan.media) || [];
    for(var i = 0; i < parts.length; i++){
      var seg = String(parts[i] || "").replace(/^\s+|\s+$/g, "");
      if(seg) html += bodyHtml(seg, null);
      if(i < media.length) html += thumbsHtml([media[i]]);
    }
    return html;
  }
  // 数一条文本里还剩几个图片占位。引用块里的和本段正文里的要分开数，
  // 才知道哪张图该进引用块、哪张该留在卡外（用户 m01680）。
  var IMG_TAG_N = /\[(?:Image attached|图片|表情|image)\]/gi;
  function imgTagCount(t){
    var hits = tidyBody(t).match(IMG_TAG_N);
    return hits ? hits.length : 0;
  }
  // 一条消息里的图按各段自己的占位认领：引用里的归那段的引用块，正文里的归那段卡外。
  // 占位总数和图片数对不上就认不准是哪张，返回 null 让调用方沿用原来的排法。
  function claimMediaBySegs(parts, media){
    var pool = media || [];
    var needTotal = 0;
    parts.forEach(function(q){
      needTotal += (q.meta.reply ? imgTagCount(q.meta.reply.text) : 0) + imgTagCount(q.body);
    });
    if(!needTotal || needTotal !== pool.length) return null;
    var cursor = 0;
    return parts.map(function(q){
      var rn = q.meta.reply ? imgTagCount(q.meta.reply.text) : 0;
      var got = pool.slice(cursor, cursor + rn + imgTagCount(q.body));
      cursor += got.length;
      return { quote: got.slice(0, rn), own: got.slice(rn) };
    });
  }
  // 纯文本/引用内的闲鱼分享也只使用来源标题与 http(s) 链接，不猜商品信息。
  function sharePattern(){
    // 只吃完整分享模板的尾句（可另起一行）；普通聊天里的同句原样保留。
    // 标题两版都在用：「」和【】。只认一种就会匹配失败，卡片画不出来、
    // 正文里还留一行「点击链接直接打开」（用户 m51324 图5/图6）
    return /【闲鱼】\s*(https?:\/\/[^\s「」【】<>]+)([^\n「【]{0,240})(?:「([^」\n]+)」|【([^\n]+?)】(?=\s|$|点击链接))(?:\s*点击链接直接打开[。.!！]?(?=[ \t]*(?:$|\r?\n)))?/g;
  }
  function plainShareHtml(text, renderText){
    var src = String(text || ""), re = sharePattern();
    var out = "", end = 0, m;
    while((m = re.exec(src))){
      var url = safeWebUrl(m[1]);
      if(!url) continue;
      out += renderText(src.slice(end, m.index)) + cardHtml({app: "闲鱼", title: m[3] || m[4] || "", url: url});
      end = re.lastIndex;
      // 用户 m01693：卡片和下面那句话中间空出一大截。模板自己带的那行换行还留在正文里，
      // 卡片又是块级元素，紧跟几个空行就成了一段空白；卡片后面的空白一律吃掉。
      while(end < src.length && /\s/.test(src.charAt(end))) end++;
    }
    return end ? out + renderText(src.slice(end)) : null;
  }
  // 用户第 4 条（B 站链接美化）：群里同一条消息里可能有两种长相，窗口里都只是纯文本——
  //   【标题】 https://www.bilibili.com/video/BV1xx411c7mD?p=1
  //   【标题】 https://b23.tv/xxxxx
  //   【标题】 https://bili2233.cn/xxxxx
  // 统一画成和分享卡（cardHtml）同一套的 .qcard 小卡：左边 B 图标、中间标题、
  // 脚下来源域名 + 「打开」，整张卡是一个 <a>。只认 http(s)（走 safeWebUrl 校验），
  // 标题和链接一律 esc 后拼字符串，不拼 innerHTML。
  // 2026-11-01（用户 m05804 图2）：微信公众号文章链接也走这条，复用同一套卡片。
  function biliPattern(){
    // 只吃 ASCII 可见字符：真链接里不会有中文，不然「…/BV1xx，好家伙」会把
    // 后面的中文连标点一起吞进 href（用户第 4 条）
    // 用户 m02993 图9：直播平台也在里面，但 biliHtml 只给「认得出是直播间」的
    // 非 B 站链接画卡，点播页（youtube.com/watch、twitch.tv/videos）照旧留文本。
    return /(https?:\/\/(?:[\w-]+\.)*(?:bilibili\.com|b23\.tv|bili2233\.cn|mp\.weixin\.qq\.com|youtube\.com|youtu\.be|twitch\.tv|douyin\.com|douyu\.com|huya\.com|kuaishou\.com)\/[^\s<>"'「」【】\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]*)/g;
  }
  // 链接前面紧贴的【标题】：标题里可能还套一层【第14集】，
  // 所以从后往前按【】配平找起点，不能简单地 indexOf("【")
  function biliTitle(pre){
    var s = String(pre || ""), i = s.length - 1;
    while(i >= 0 && (s.charAt(i) === " " || s.charAt(i) === "\t")) i--;
    if(i < 0 || s.charAt(i) !== "】") return { title: "", desc: "", pre: s };
    var d = 0, j = i;
    for(; j >= 0; j--){
      var ch = s.charAt(j);
      if(ch === "】") d++;
      else if(ch === "【"){ d--; if(!d) break; }
    }
    if(j < 0) return { title: "", desc: "", pre: s };
    var title = s.slice(j + 1, i).trim();
    if(!title || title.length > 160) return { title: "", desc: "", pre: s };
    return { title: title, desc: "", pre: s.slice(0, j) };
  }
  // B 站分享正文里的标题与 UP 主：除「【标题】 URL」外，还常见
  // 「【补档】ykn钓螃蟹 UP主: 千早凝华洛 - URL」「[Shared Video] 标题\nUP主: …\nURL」
  // 以及「标题 - 哔哩哔哩 URL」，把标题与 UP 主收进卡片，不再漏在卡片外面。
  function biliShareTitle(pre){
    var s = String(pre || "");
    var sm = /(?:^|\n)\[Shared Video\]\s*([^\n]{1,160})\r?\n(UP主\s*[:：][^\n]*)\s*$/i.exec(s);
    if(sm){
      return { title: sm[1].trim(), desc: sm[2].trim(), pre: s.slice(0, sm.index) };
    }
    var nl = s.lastIndexOf("\n");
    var head = nl >= 0 ? s.slice(0, nl + 1) : "";
    var line = nl >= 0 ? s.slice(nl + 1) : s;
    if(!line.trim() && nl >= 0){
      var prevBody = s.slice(0, nl).replace(/\r$/, "");
      var nl2 = prevBody.lastIndexOf("\n");
      head = nl2 >= 0 ? prevBody.slice(0, nl2 + 1) : "";
      line = nl2 >= 0 ? prevBody.slice(nl2 + 1) : prevBody;
    }
    var trimmed = line.trim();
    var um = /^([^\n]{1,160}?)\s*UP主\s*[:：]\s*([^\n]{1,80}?)(?:\s*[-–—|·]\s*|\s*)$/i.exec(trimmed);
    if(um && um[1].trim()){
      return { title: um[1].trim(), desc: "UP主: " + um[2].trim(), pre: head };
    }
    // 兼容两行格式：「标题\nUP主: xxx」
    var upOnly = /^UP主\s*[:：]\s*([^\n]{1,80}?)(?:\s*[-–—|·]\s*|\s*)$/i.exec(trimmed);
    if(upOnly && head){
      var hNoNl = head.replace(/\r?\n$/, "");
      var nl3 = hNoNl.lastIndexOf("\n");
      var hPre = nl3 >= 0 ? hNoNl.slice(0, nl3 + 1) : "";
      var hTitle = (nl3 >= 0 ? hNoNl.slice(nl3 + 1) : hNoNl).trim();
      if(hTitle && hTitle.length <= 160){
        return { title: hTitle, desc: "UP主: " + upOnly[1].trim(), pre: hPre };
      }
    }
    var bm = /^([^\n]{1,160}?)\s*[-–—_|]\s*(?:哔哩哔哩|bilibili)(?:_bilibili)?\s*$/i.exec(trimmed);
    if(bm && bm[1].trim()){
      return { title: bm[1].trim(), desc: "", pre: head };
    }
    // 兼容「【标题】 - URL」和「【标题】\nURL」
    var sTrim = s.replace(/[ \t\r\n\-–—:：]+$/, "");
    if(sTrim.length !== s.length && sTrim.charAt(sTrim.length - 1) === "】"){
      var c2 = biliTitle(sTrim);
      if(c2.title) return c2;
    }
    return biliTitle(s);
  }
  // 用户 m02993 图9：同一条哔哩哔哩链接，直播 / 视频 / 专栏 / 动态 是四种东西，
  // 以前不管哪种都写「哔哩哔哩视频」，点开才发现是直播间。
  // b23.tv 这种短链看不出类型，就返回空串（标题退回「哔哩哔哩链接」）。
  function biliKind(url){
    var u = String(url || ""), host = "";
    try { host = new URL(u).hostname.replace(/^www\./, "").toLowerCase(); } catch(e){ host = ""; }
    if(host === "live.bilibili.com" || /\/live\//i.test(u) || /[?&]room_id=/i.test(u)) return "直播";
    if(/\/video\//i.test(u) || /\/bv[0-9a-z]{8,}/i.test(u)) return "视频";
    if(/\/read\//i.test(u) || /\/cv\d+/i.test(u)) return "专栏";
    if(host === "t.bilibili.com" || /\/opus\//i.test(u)) return "动态";
    return "";
  }
  function isWechatUrl(url){
    // 用户 m13271：公众号文章有两种长相——旧式 /s/<id>，以及分享出来的 /s?__biz=… 长链接。
    // 以前只认 /s/，带问号的那种就漏成一行纯文本，既不成卡，后面还挂着「拉黑」。
    return /^https?:\/\/mp\.weixin\.qq\.com\/s(?:[\/?#]|$)/i.test(String(url || ""));
  }
  function biliHtml(text, renderText){
    // 用户第 4 条：正文 / 引用原话里的 B 站链接（bilibili.com、b23.tv、bili2233.cn 几种长相）
    // 统一画成可点的小卡，视觉跟分享卡（.qcard）一套；只放行 http(s)，
    // 标题和链接一律 esc 后拼字符串，不拼 innerHTML
    var src = String(text || ""), re = biliPattern(), out = "", end = 0, m;
    while((m = re.exec(src))){
      var raw = m[1], url = raw, tail = "";
      // 链接后面紧跟中文标点时不吞进 href（…/BV1xx，好家伙）
      var cutP = url.match(/[，。、；：）】」』！？,.;:!?]+$/);
      if(cutP){ tail = cutP[0]; url = url.slice(0, url.length - tail.length); }
      var href = safeWebUrl(url);
      if(!href) continue;   // 不是 http(s) 就留给下面的文本，绝不拼进 href
      var cut = biliShareTitle(src.slice(end, m.index));
      // 2026-11-01（用户 m05804 图2）：微信文章不猜标题、不发请求，先给一张
      // 固定标题的站内卡；链接前面若带了【标题】，就用那个标题。
      if(isWechatUrl(href)){
        var wcut = biliTitle(src.slice(end, m.index));
        out += renderText(wcut.pre) +
               cardHtml({ app: "微信公众号", title: wcut.title || "微信公众号文章", url: href,
                          lt: wcut.title ? 0 : 1 });
        end = m.index + raw.length - tail.length;
        continue;
      }
      // 用户 m02993 图9：非 B 站域名只有认得出是直播间才画卡，否则整段留给文本
      var live = liveInfo(href), hh = "";
      try { hh = new URL(href).hostname.replace(/^www\./, "").toLowerCase(); } catch(e2){ hh = ""; }
      if(!/(^|\.)(bilibili\.com|b23\.tv|bili2233\.cn)$/.test(hh) && !live) continue;
      // 用户 m02993 图9：卡片的标题位写清是哪种内容，别一律「哔哩哔哩视频」；
      // 直播间写「直播间 <房号>」，配 LIVE 图标 + 红色「直播」徽标。
      var kind = live ? "直播" : biliKind(href);
      var defTitle = live ? ("直播间" + (live.room ? " " + live.room : ""))
                          : (kind ? ("哔哩哔哩" + kind) : "哔哩哔哩链接");
      out += renderText(cut.pre) +
             cardHtml({ app: live ? (live.site || "直播") : "哔哩哔哩",
                        title: cut.title || defTitle, desc: cut.desc || "", kind: kind, url: href,
                        lt: (!live && !cut.title) ? 1 : 0 });
      end = m.index + raw.length - tail.length;
    }
    return end ? out + renderText(src.slice(end)) : null;
  }
  // 正文里夹着的 B 站分享链接：richText → biliHtml 会就地画卡，卡片被塞进 .mono 里，
  // 变成块级兄弟掉在文字下面，还跟着一行「33 字」（用户 m13750 图：卡片在下面、
  // 不在右侧；那条「Mcp_management service」就是这么来的）。这里先把链接抽成卡，
  // 交给外面排版，正文只剩文字，才能跟纯 Json card 那条（喝水喜欢留杯底）长一个样。
  // 返回 null 表示这条正文里没有可抽的卡，调用方一切照旧。
  function pullTextCards(txt){
    var src = String(txt || ""), re = biliPattern(), html = "", rest = "", end = 0, m, hit = false;
    while((m = re.exec(src))){
      var raw = m[1], url = raw, tail = "";
      var cutP = url.match(/[，。、；：）】」』！？,.;:!?]+$/);
      if(cutP){ tail = cutP[0]; url = url.slice(0, url.length - tail.length); }
      var href = safeWebUrl(url);
      if(!href) continue;
      var cut = biliShareTitle(src.slice(end, m.index));
      // 微信文章和 B 站链接一样先抽出来，正文不会被卡在 .mono 里掉到下一行
      if(isWechatUrl(href)){
        var wcut2 = biliTitle(src.slice(end, m.index));
        rest += wcut2.pre;
        html += cardHtml({ app: "微信公众号", title: wcut2.title || "微信公众号文章", url: href,
                           lt: wcut2.title ? 0 : 1 });
        end = m.index + raw.length - tail.length;
        hit = true;
        continue;
      }
      var hh = "", live = liveInfo(href);
      try { hh = new URL(href).hostname.replace(/^www\./, "").toLowerCase(); } catch(e3){ hh = ""; }
      // 只有 B 站自己（以及认得出的直播间）才抽成卡，别的平台留给 richText 原样画
      if(!/(^|\.)(bilibili\.com|b23\.tv|bili2233\.cn)$/.test(hh) && !live) continue;
      var kind = live ? "直播" : biliKind(href);
      var defTitle = live ? ("直播间" + (live.room ? " " + live.room : ""))
                          : (kind ? ("哔哩哔哩" + kind) : "哔哩哔哩链接");
      rest += cut.pre;
      html += cardHtml({ app: live ? (live.site || "直播") : "哔哩哔哩",
                         title: cut.title || defTitle, desc: cut.desc || "", kind: kind, url: href,
                         lt: (!live && !cut.title) ? 1 : 0 });
      end = m.index + raw.length - tail.length;
      hit = true;
    }
    // 用户 m18492：GitHub 链接也抽成卡。留在 .mono 里它同样会掉到文字下面，
    // 还多挂一行「N 字」，跟 B 站链接一个毛病。
    if(rest && /github\.com/i.test(rest)){
      var ghRe = new RegExp(GH_RE.source, "gi"), ghM, ghTxt = "", ghCards = "", ghEnd = 0;
      while((ghM = ghRe.exec(rest))){
        var gRaw = ghM[0], gUrl = gRaw, gTail = "";
        var gCut = gUrl.match(/[，。、；：）】」』！？,.;:!?]+$/);
        if(gCut){ gTail = gCut[0]; gUrl = gUrl.slice(0, gUrl.length - gTail.length); }
        var gHref = safeWebUrl(gUrl);
        if(!gHref) continue;
        var gp = ghParse(gHref);
        if(!gp) continue;
        ghTxt += rest.slice(ghEnd, ghM.index);
        ghCards += ghFromUrl(gp, gHref, "");
        ghEnd = ghM.index + gRaw.length - gTail.length;
        hit = true;
      }
      if(ghEnd){ ghTxt += rest.slice(ghEnd); rest = ghTxt; html += ghCards; }
    }
    if(!hit) return null;
    rest += src.slice(end);
    rest = rest.replace(/[ \t]+$/gm, "").replace(/\n{2,}/g, "\n").replace(/^\s+|\s+$/g, "");
    return { html: html, rest: rest };
  }
  // 用户 m12833 第 2 条：推文链接（x.com / twitter.com 的 status）在正文里只是纯文本，
  // 看不出里面说了什么。正文渲染是同步的、浏览器又直连不了 x.com，所以先画一张骨架卡
  // （带 data-tw），整段渲染完由 fillTweets() 向后端要数据再重画成完整卡片。
  // 用户 m00468：链接尾巴的 ?a=...&s=19 没被吃掉，被当成正文画在卡片下面。
  // 2026-11-18：/photo/1 这种路径尾巴同样漏——待发里 X 卡下面挂着一行
  // 「/photo/1?a=…&s=19」。尾巴改成从 / ? # 任一字符起都吃掉。
  var TW_RE = /https?:\/\/(?:www\.|mobile\.)?(?:x|twitter)\.com\/(?:([A-Za-z0-9_]{1,20})\/)?status(?:es)?\/(\d{6,25})(?:[/?#][^\s<>"'「」【】\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]*)?/gi;
  var TW_LOGO = "<svg viewBox='0 0 24 24' width='15' height='15' aria-hidden='true'><path fill='currentColor' d='M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z'/></svg>";
  var TW_CACHE = Object.create(null);
  // 用户 m24364：推文图按群/私聊归属，同一条推文在不同会话各记一次。
  var TW_OWNED = Object.create(null);
  function twSid(){ return String(curSid || ""); }
  function twOwnKey(id){ return twSid() + "|" + id; }
  function twNum(n){
    n = Number(n) || 0;
    if(n >= 100000000) return (n / 100000000).toFixed(1).replace(/\.0$/, "") + "亿";
    if(n >= 10000) return (n / 10000).toFixed(1).replace(/\.0$/, "") + "万";
    return String(n);
  }
  function twDur(s){
    s = Math.round(Number(s) || 0);
    if(s <= 0) return "";
    var m = Math.floor(s / 60), r = s % 60;
    return m + ":" + (r < 10 ? "0" + r : r);
  }
  function tweetSkeleton(id, handle){
    return "<a class='qcard tw' data-tw='" + esc(id) + "' href='https://x.com/i/status/" + esc(id) +
           "' target='_blank' rel='noopener noreferrer'>" +
           "<span class='qc-row'><span class='qc-logo tw'>" + TW_LOGO + "</span>" +
           "<span class='qc-main'><span class='qc-t'>" + (handle ? "@" + esc(handle) : "推文") + "</span>" +
           "<span class='qc-d'>X（推特）</span></span><span class='qc-go'>↗</span></span></a>";
  }
  function tweetHtml(text, renderText){
    // 必须每调用一次新建一个正则对象：renderText 就是 richText，它会递归回到这里，
    // 共用一个全局正则的话 lastIndex 被内层重置，外层 while 永远走不完（死循环到
    // 「Invalid string length」）。用户 m12833 第 2 条落地时的第一个 bug。
    var src = String(text || ""), out = "", end = 0, m;
    var re = new RegExp(TW_RE.source, "gi");
    while((m = re.exec(src))){
      out += renderText(src.slice(end, m.index)) + tweetSkeleton(m[2], m[1] || "");
      end = re.lastIndex;
    }
    return end ? out + renderText(src.slice(end)) : null;
  }
  function tweetCardHtml(d){
    var name = String(d.name || d.handle || "推文");
    // 头像和配图都由后端代取后存进插件自己的 media_cache（浏览器直连 pbs.twimg.com
    // 会卡到超时），这里一律换成同源的 /media；万一后端给的是外链才原样用。
    function twSrc(v){
      var s = String(v || "");
      if(!s) return "";
      return s.indexOf("http") === 0 ? s : (API + "/media?path=" + encodeURIComponent(s));
    }
    var av = twSrc(d.avatar);
    var med = (d.media || []).slice(0, 4);
    var medHtml = "";
    if(med.length){
      medHtml = "<span class='tw-med n" + med.length + "'>" + med.map(function(x){
        var th = twSrc(x.thumb || x.url);
        if(!th) return "";
        return "<span class='tw-mi'><img loading='lazy' decoding='async' referrerpolicy='no-referrer' src='" +
               esc(th) + "' alt='' onerror=\"this.parentNode.classList.add('bad');this.remove()\">" +
               (x.kind === "video" ? "<span class='tw-play'>▶" + (x.dur ? " " + twDur(x.dur) : "") + "</span>" : "") +
               "</span>";
      }).join("") + "</span>";
    }
    var stats = [];
    if(d.replies) stats.push("💬 " + twNum(d.replies));
    if(d.retweets) stats.push("🔁 " + twNum(d.retweets));
    if(d.likes) stats.push("♥ " + twNum(d.likes));
    if(d.views) stats.push("👁 " + twNum(d.views));
    var foot = TW_LOGO + " X（推特）" + (d.when ? " · " + esc(d.when) : "") +
               (stats.length ? " · " + esc(stats.join(" ")) : "");
    return "<a class='qcard tw' href='" + esc(d.url || ("https://x.com/i/status/" + d.id)) + "'" +
           " target='_blank' rel='noopener noreferrer'>" +
           "<span class='tw-hd'>" +
           (av ? "<img class='tw-av' loading='lazy' referrerpolicy='no-referrer' src='" + esc(av) +
                 "' alt='' onerror=\"this.remove()\">"
               : "<span class='tw-av ph'>" + esc(String(name).slice(0, 1)) + "</span>") +
           "<span class='tw-who'><span class='tw-nm'>" + esc(name) + "</span>" +
           (d.handle ? "<span class='tw-hd2'>@" + esc(d.handle) + "</span>" : "") +
           "</span></span>" +
           (d.text ? "<span class='tw-tx'>" + esc(d.text) + "</span>" : "") +
           medHtml +
           "<span class='qc-ft'><span class='qc-src'>" + foot + "</span>" +
           "<span class='qc-open'>打开</span></span></a>";
  }
  function twPaint(id, root){
    root = root || document;
    var d = TW_CACHE[id];
    if(!d) return;
    var cards = [].slice.call(root.querySelectorAll(".qcard[data-tw='" + id + "']"));
    cards.forEach(function(a){
      if(d.ok) a.outerHTML = tweetCardHtml(d);
      else a.classList.add("tw-bad");
    });
  }
  function fillTweets(root){
    root = root || document;
    var nodes = [].slice.call(root.querySelectorAll(".qcard[data-tw]"));
    if(!nodes.length) return;
    var seen = Object.create(null);
    nodes.forEach(function(a){
      var id = a.getAttribute("data-tw") || "";
      if(!id || seen[id]) return;
      seen[id] = 1;
      var got = TW_CACHE[id];
      if(got === null) return;            // 已经在请求里了
      if(got){
        twPaint(id, root);
        // 图已经在前端缓存里，但服务端可能还没记这个会话的归属；静默补一次。
        if(twSid() && !TW_OWNED[twOwnKey(id)]){
          TW_OWNED[twOwnKey(id)] = 1;
          fetch(API + "/tweet?u=" + encodeURIComponent("https://x.com/i/status/" + id) +
                "&sid=" + encodeURIComponent(twSid())).catch(function(){});
        }
        return;
      }
      TW_CACHE[id] = null;
      fetch(API + "/tweet?u=" + encodeURIComponent("https://x.com/i/status/" + id) +
            "&sid=" + encodeURIComponent(twSid()))
        .then(function(r){ return r.json(); })
        .then(function(d){ TW_CACHE[id] = (d && d.ok) ? d : { ok: false }; if(twSid()) TW_OWNED[twOwnKey(id)] = 1; })
        .catch(function(){ TW_CACHE[id] = { ok: false }; })
        .then(function(){ TW_CACHE[id] && twPaint(id); });
    });
  }
  // v4.87（用户 m11237 第 4 条）：裸链接卡片（对方只发了个 URL，QQ 没带标题）先画通用标题，
  // 这里向后端要真实标题再补进去；抓不到就一直保持通用文案，不阻塞渲染、不闪。
  // 后端按 URL 落盘缓存，同一个链接只真抓一次。
  var LT_CACHE = Object.create(null);   // url -> 标题 | ""（确认没有） | null（请求中）
  function ltApply(el, title){
    var t = el.querySelector(".qc-t");
    if(!t || !title) return;
    t.textContent = String(title);
    el.setAttribute("data-lt-done", "1");
  }
  function fillLinkTitles(root){
    root = root || document;
    var nodes = [].slice.call(root.querySelectorAll(".qcard[data-lt]"));
    for(var i = 0; i < nodes.length; i++){
      var el = nodes[i];
      if(el.getAttribute("data-lt-done") === "1") continue;
      var url = el.getAttribute("data-lt") || "";
      if(!url) continue;
      if(url in LT_CACHE){
        if(LT_CACHE[url]) ltApply(el, LT_CACHE[url]);
        continue;                       // 请求中或已确认没有标题
      }
      LT_CACHE[url] = null;
      (function(u){
        fetch(API + "/link-title?url=" + encodeURIComponent(u))
          .then(function(r){ return r.json(); })
          .then(function(d){ LT_CACHE[u] = (d && d.ok && d.title) ? String(d.title) : ""; })
          .catch(function(){ LT_CACHE[u] = ""; })
          .then(function(){ if(LT_CACHE[u]) fillLinkTitles(); });
      })(url);
    }
  }
  // 快照详情、引用块、转发弹层这些不是走 swapWinBody 的，挂一个观察器兜底；
  // 合并到 150ms 一次，避免轮询重绘时反复扫描。
  var ltObs = null;
  function ltWatch(){
    if(ltObs || typeof MutationObserver === "undefined" || !document.body) return;
    var timer = null;
    ltObs = new MutationObserver(function(){
      if(timer) return;
      timer = setTimeout(function(){ timer = null; fillLinkTitles(); fillGitHub(); }, 150);
    });
    ltObs.observe(document.body, {childList: true, subtree: true});
  }
  // 用户 m18492：正文里的 github.com 链接以前就是一行裸网址，看不出是仓库、issue 还是文件。
  // 跟推文卡一套做法：先按 URL 画 owner/repo 骨架，整段渲染完由 fillGitHub() 向后端要一次
  // 仓库信息（描述、star、主语言）再重画成完整卡片；取不到就一直留着骨架，不闪、不空转。
  // blob / tree / commit / releases / 用户主页没什么可展示的，直接按路径画完，不发请求。
  var GH_LOGO = "<svg viewBox='0 0 16 16' width='16' height='16' aria-hidden='true'>" +
    "<path fill='currentColor' d='M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.012 8.012 0 0 0 16 8c0-4.42-3.58-8-8-8z'/></svg>";
  var GH_RE = /https?:\/\/(?:www\.)?(?:github\.com|gist\.github\.com)\/[^\s<>"'「」【】\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+/gi;
  function ghParse(url){
    var s = String(url || ""), m;
    m = /^https?:\/\/(?:www\.)?gist\.github\.com\/(?:[^\/?#\s]+\/)?([0-9a-fA-F]{5,})/.exec(s);
    if(m) return { kind: "gist", id: m[1] };
    m = /^https?:\/\/(?:www\.)?github\.com\/([^\/?#\s]+)(?:\/([^\/?#\s]+))?([^?#\s]*)/i.exec(s);
    if(!m) return null;
    var owner = m[1] || "";
    var repo = String(m[2] || "").replace(/\.git$/i, "");
    var segs = String(m[3] || "").split("/").filter(function(x){ return !!x; });
    var kind = "repo";
    if(!repo) kind = "user";
    else if(segs.length){
      var head = segs[0].toLowerCase();
      if((head === "issues" || head === "pull") && segs[1] && /^\d+$/.test(segs[1])) kind = (head === "pull") ? "pull" : "issue";
      else if(head === "releases") kind = "releases";
      else if(head === "commit") kind = "commit";
      else kind = "path";
    }
    return { kind: kind, owner: owner, repo: repo, segs: segs };
  }
  // 这几种才需要问后端；其余本地就能画完
  function ghFillable(p){
    return !!p && (p.kind === "repo" || p.kind === "issue" || p.kind === "pull" || p.kind === "gist");
  }
  function ghLocalTitle(p){
    if(p.kind === "repo") return p.owner + "/" + p.repo;
    if(p.kind === "issue" || p.kind === "pull") return (p.kind === "pull" ? "Pull request" : "Issue") + " #" + p.segs[1];
    if(p.kind === "gist") return "Gist " + String(p.id).slice(0, 8);
    if(p.kind === "user") return p.owner;
    if(p.kind === "releases") return "Releases";
    if(p.kind === "commit") return "提交 " + String(p.segs[1] || "").slice(0, 7);
    return p.segs.length ? p.segs[p.segs.length - 1] : (p.owner + "/" + p.repo);
  }
  function ghLocalDesc(p){
    if(p.kind === "repo") return "GitHub 仓库";
    if(p.kind === "issue") return p.owner + "/" + p.repo + " · Issue";
    if(p.kind === "pull") return p.owner + "/" + p.repo + " · Pull request";
    if(p.kind === "gist") return "GitHub Gist";
    if(p.kind === "user") return "GitHub 用户";
    if(p.kind === "commit") return p.owner + "/" + p.repo;
    if(p.kind === "releases") return p.owner + "/" + p.repo;
    return p.segs.slice(1).join("/") || (p.owner + "/" + p.repo);
  }
  // o.foot 已经是拼好的 HTML（里面的文字自己 esc 过），这里不再整体转义
  function ghCard(o){
    var head = "<span class='qc-row'><span class='qc-logo gh'>" + GH_LOGO + "</span>" +
      "<span class='qc-main'><span class='qc-t'>" + esc(o.title) + "</span>" +
      (o.desc ? "<span class='qc-d'>" + esc(o.desc) + "</span>" : "") +
      "</span><span class='qc-go'>↗</span></span>";
    var foot = "<span class='qc-ft'><span class='qc-src'>" + (o.foot || "GitHub") + "</span>" +
      "<span class='qc-open'>打开</span></span>";
    return "<a class='qcard gh'" + (o.fill ? " data-gh='" + esc(o.href) + "'" : "") +
      (o.pre ? " data-gh-t='" + esc(o.pre) + "'" : "") +
      " href='" + esc(o.href) + "' target='_blank' rel='noopener noreferrer'" +
      ">" + head + foot + "</a>";
  }
  function ghFromUrl(p, href, preTitle){
    return ghCard({ href: href, title: preTitle || ghLocalTitle(p), desc: ghLocalDesc(p),
                    foot: "GitHub", fill: ghFillable(p), pre: preTitle || "" });
  }
  // 后端数据到了：仓库补 star / 主语言，issue 补编号与状态，标题描述都换真的
  function ghCardFromData(d, href, preTitle){
    var title = String(d.title || ""), desc = String(d.desc || ""), foot = "GitHub";
    if(d.kind === "repo"){
      if(preTitle) title = preTitle;
      var bits = ["GitHub"];
      if(d.stars) bits.push("★ " + twNum(d.stars));
      if(d.lang) bits.push("<i class='qc-dot' style='background:" + esc(d.color || "#8b949e") + "'></i>" + esc(d.lang));
      if(d.archived) bits.push("已归档");
      foot = bits.join(" · ");
      if(!desc && d.repo_full) desc = d.repo_full + " · GitHub 仓库";
    } else if(d.kind === "issue" || d.kind === "pull"){
      var b2 = [];
      if(d.repo_full) b2.push(esc(d.repo_full));
      b2.push("#" + esc(String(d.no || "")) + (d.state ? " " + esc(d.state) : ""));
      if(d.comments) b2.push(esc(String(d.comments)) + " 条评论");
      foot = b2.join(" · ");
    } else if(d.kind === "gist"){
      foot = "GitHub Gist";
    }
    return ghCard({ href: href, title: title || preTitle || href, desc: desc, foot: foot });
  }
  var GH_CACHE = Object.create(null);   // href -> 数据 | {ok:false} | null（请求中）
  function ghPaint(url, root){
    root = root || document;
    var d = GH_CACHE[url];
    if(!d) return;
    var nodes = [].slice.call(root.querySelectorAll(".qcard.gh[data-gh]"));
    nodes.forEach(function(a){
      if(a.getAttribute("data-gh") !== url) return;
      if(!d.ok){ a.classList.add("gh-bad"); return; }
      a.outerHTML = ghCardFromData(d, a.getAttribute("href") || url, a.getAttribute("data-gh-t") || "");
    });
  }
  function fillGitHub(root){
    root = root || document;
    var nodes = [].slice.call(root.querySelectorAll(".qcard.gh[data-gh]"));
    if(!nodes.length) return;
    var seen = Object.create(null);
    nodes.forEach(function(a){
      var url = a.getAttribute("data-gh") || "";
      if(!url || seen[url]) return;
      seen[url] = 1;
      var got = GH_CACHE[url];
      if(got === null) return;              // 已经在请求里了
      if(got){ ghPaint(url, root); return; }
      GH_CACHE[url] = null;
      fetch(API + "/github?url=" + encodeURIComponent(url))
        .then(function(r){ return r.json(); })
        .then(function(d){ GH_CACHE[url] = (d && d.ok) ? d : { ok: false }; })
        .catch(function(){ GH_CACHE[url] = { ok: false }; })
        .then(function(){ GH_CACHE[url] && ghPaint(url); });
    });
  }
  // 跟 tweetHtml 一样每调用一次新建正则：renderText 就是 richText，它会递归回到这里，
  // 共用一个全局正则的话 lastIndex 被内层重置，外层 while 永远走不完。
  function githubHtml(text, renderText){
    var src = String(text || ""), out = "", end = 0, m;
    var re = new RegExp(GH_RE.source, "gi");
    while((m = re.exec(src))){
      var raw = m[0], url = raw, tail = "";
      // 用户本轮（G6）：正文里「来源：事件复盘(https://github.com/…)」这种 URL 被 ASCII
      // 圆括号包住的写法，GH_RE 的字符类不排除 ASCII 括号，右括号会被一起吞进 URL，
      // 左括号留在正文里，渲染成「事件复盘(」+ 卡片。成对时整对括号一起吃掉、只留卡片；
      // 只有单边括号时也不留半个。
      var leadP = (m.index > 0 && src.charAt(m.index - 1) === "(");
      var cutP = url.match(/[，。、；：）】」』！？,.;:!?]+$/);
      if(cutP){ tail = cutP[0]; url = url.slice(0, url.length - tail.length); }
      // 先剥句末标点再配平括号：(url). 这种也能把右括号吃掉，不留半个
      var closeP = /\)+$/.exec(url);
      if(closeP){
        // URL 自己配平的括号（foo_(bar)）不动，只吃多出来的右括号
        var nOpen = (url.match(/\(/g) || []).length, nClose = (url.match(/\)/g) || []).length;
        if(nClose > nOpen) url = url.slice(0, url.length - (nClose - nOpen));
      }
      var href = safeWebUrl(url);
      if(!href) continue;
      var p = ghParse(href);
      if(!p) continue;
      var cut = biliTitle(src.slice(end, leadP ? m.index - 1 : m.index));
      out += renderText(cut.pre) + ghFromUrl(p, href, cut.title);
      end = m.index + raw.length - tail.length;
    }
    return end ? out + renderText(src.slice(end)) : null;
  }
  // 卡片/转发/文件已经单独画出来了，正文里残留的分享模板要剥掉，
  // 否则卡片下面还挂一行「点击链接直接打开」（用户 m51324 图5）
  function stripShareText(t){
    var s = String(t == null ? "" : t);
    s = s.replace(sharePattern(), "");
    s = s.replace(/点击链接直接打开[。.!！]?/g, "");
    return s.replace(/[ \t]+\n/g, "\n").replace(/\n{2,}/g, "\n").replace(/^\s+|\s+$/g, "");
  }
  // 美化字数统一按用户可见正文计算，不把时间、昵称、message_id 和 XML 壳算进去。
  function displayCharCount(m, preMeta){
    var text = String(m.text || "");
    if(m.role === "user"){
      var ps = preMeta ? [{body: text}] : splitMetaAll(tidyBody(text));
      return ps.reduce(function(n, p){ return n + visLen(tidyBody2(p.body, m.media && m.media.length)); }, 0);
    }
    if(m.role === "assistant"){
      text = text.replace(/^\[\d{1,2}:\d{2}\]\s*/, "").replace(/^【[^】]{1,24}】\s*/, "");
      return parseAssistant(text).reduce(function(n, s){ return n + visLen(s.text); }, 0);
    }
    return visLen(text);
  }
  // 一条消息 = 一张卡：左侧 role 色条、头部是元数据标签、正文只剩内容
  // 用户 m11091 第 3 条：QQ 官方机器人（塔罗牌、抽卡这类）发的是 markdown 消息，原文：
  //   [00:06] [message_id: …] [user_nickname: AronaBot, user_id: …] |
  //   [At 1575945754(nickname: Enderman)][@某人](mqqapi://markdown/mention?…)
  //   看看老师抽到了什么: …长释义… ![img #208px #409px](https://qqbot.ugcimg.cn/…)
  // 以前按普通群消息铺开：正文里一串 markdown 语法、释义占大半屏、图还要再占一块。
  // 这两个特征只有官方机器人的 markdown 消息才有，普通群消息不会误伤。
  var BOT_MD_RE = /mqqapi:\/\/markdown\/mention|qqbot\.ugcimg\.cn/i;
  function isBotMarkdown(t){ return BOT_MD_RE.test(String(t == null ? "" : t)); }
  // 用户 m12198 图1/图3：QQ 官方机器人（运势、抽卡、塔罗这类）发的是 markdown 消息，
  // 群里渲染成一张卡片：标题、正文、配图、一排可点的指令按钮。原文里这些分别是
  //   # 标题 / ***粗体*** / ```html 代码块 / > 引用前缀 / ➢ [文字](mqqapi://aio/inlinecmd?…)
  //   / [](%7B%22version%22%3A2%7D)（QQ 的「菜单」按钮占位）
  // 以前一律当普通正文铺开，窗口里看到的就是一堆 markdown 语法。
  // 只给机器人卡片用（bodyHtml 的第 6 个参数），普通群消息不受影响。
  // 用户 m12469：字数气泡以前由 tailChip 插在 .mono 末尾，正文按行拆成 .qqmd-p 之后，
  // 气泡落在块级段落后面只能另起一行（「5 字 拉黑」孤零零挂在正文下面）。
  // 调用方把气泡放进 QQMD_TAIL，最后一段是段落就塞进段落里，跟文字排在同一行。
  var QQMD_TAIL = "";
  function qqMdHtml(t){
    var lines = String(t == null ? "" : t).split(/\r\n|\r|\n/);
    var out = "", buf = [], fence = [], inFence = false, lastKind = "";
    function flushText(){
      if(!buf.length) return;
      var s = buf.join("\n");
      buf = [];
      if(!s.trim()) return;
      out += "<div class='qqmd-p'>" + qqMdInline(s) + "</div>";
      lastKind = "p";
    }
    function flushFence(){
      if(!fence.length) return;
      out += "<pre class='qqmd-code'>" + esc(fence.join("\n")) + "</pre>";
      lastKind = "pre";
      fence = [];
    }
    for(var i = 0; i < lines.length; i++){
      var ln = lines[i];
      if(/^\s*```/.test(ln)){
        if(inFence){ flushFence(); inFence = false; }
        else { flushText(); inFence = true; }
        continue;
      }
      if(inFence){ fence.push(ln); continue; }
      // QQ 的「菜单」按钮占位，浏览器里点不了，留着只是一串 %7B%22version%22…
      if(/^\s*\[\]\([^)]*%7B%22version%22%3A2%7D[^)]*\)\s*$/.test(ln)) continue;
      // 卡片正文整段包在 > 里，剥掉前缀
      var q = ln.replace(/^\s*(?:>\s?)+/, "");
      // 指令按钮：➢ [文字](mqqapi://aio/inlinecmd?…)
      var cm = q.match(/^\s*[➢►▶]\s*(.*)$/);
      if(cm){ flushText(); out += "<div class='qqmd-cmd'>" + qqMdInline(cm[1]) + "</div>"; lastKind = "cmd"; continue; }
      // 标题
      var hm = q.match(/^\s*#{1,6}\s+(.+?)\s*#*\s*$/);
      if(hm){ flushText(); out += "<div class='qqmd-h'>" + qqMdInline(hm[1]) + "</div>"; lastKind = "h"; continue; }
      buf.push(q);
    }
    flushFence();
    flushText();
    if(QQMD_TAIL){
      // 最后一块是段落就塞进段落里（跟文字同一行）；是代码块/指令/标题就接在后面
      var k = lastKind === "p" ? out.lastIndexOf("</div>") : -1;
      out = k >= 0 ? out.slice(0, k) + QQMD_TAIL + out.slice(k) : out + QQMD_TAIL;
    }
    return out;
  }
  // 行内：***粗体*** → **粗体**（inlineMd 只认两个星号），
  // [文字](mqqapi://…) → 文字（QQ 的指令按钮，浏览器里点不了，只留文字）
  function qqMdInline(s){
    var t = String(s == null ? "" : s);
    // QQ 的「菜单」按钮占位，浏览器里点不了，留着只是一串 %7B%22version%22…
    t = t.replace(/\[\]\([^)]*%7B%22version%22%3A2%7D[^)]*\)/g, "");
    // ***粗体*** → **粗体**（下面只认两个星号）
    t = t.replace(/\*\*\*([^*\n]+?)\*\*\*/g, "**$1**");
    // [文字](mqqapi://…) → 文字（QQ 的指令按钮，浏览器里点不了，只留文字）
    t = t.replace(/\[([^\]\n]*)\]\(mqqapi:\/\/[^)\s]*\)/g, "$1");
    // 粗体 / 行内代码先换成占位符，交给 richText 处理 @ 徽章和表情，最后再换回来
    var stash = [];
    function keep(html){ stash.push(html); return "\u0000QB" + (stash.length - 1) + "\u0000"; }
    t = t.replace(/\*\*([^*\n]{1,140}?)\*\*/g, function(_, x){ return keep("<b>" + esc(x) + "</b>"); });
    t = t.replace(/`([^`\n]{1,220}?)`/g, function(_, x){ return keep("<code class='ic'>" + esc(x) + "</code>"); });
    return richText(t).replace(/\u0000QB(\d+)\u0000/g, function(_, i){ return stash[+i]; });
  }
  function botCardHtml(m, idx, mode, ts, extra, grp, tailExtra){
    var raw = String((mode === "mixed" ? rawOf(m) : m.text) || "");
    // 图片地址必须趁原文还没洗之前抠出来：tidyBody 会把 ![img …](url) 换成「[图片]」，
    // 链接一丢就点不开了
    var pics = [], re = /!\[img[^\]]*\]\(\s*([^)\s]+)\s*\)/gi;
    // 只锚定完整 markdown 命中，别让普通/截断 [图片] 占位把已知图片挪走。
    // 标记仅在此函数的展示副本中存在，并避开原文本身；同 URL 的每次出现各有槽位。
    var marker = "\u0000botpic";
    while(raw.indexOf(marker) >= 0) marker += "_";
    var marked = raw.replace(re, function(_, u){
      var n = pics.length; pics.push(u); return marker + n + "\u0000";
    });
    var parts = splitMetaAll(tidyBody(marked));
    var p = parts[0] || { meta: {}, body: raw };
    var meta = p.meta || {};
    var body = String(p.body || "");
    // @ 已经在头部做成徽章，正文里那串 At token 不再重复。
    // 用户 m12198 图1：以前这里把正文里所有 At token 一律删掉，可 splitMeta 只把
    // 「开头那一段」收进 meta.at；QQ 机器人 markdown 消息的 @ 在第二行（菜单链接后面），
    // 收不进头部、又被这里删掉，整行 @ 就凭空消失了。现在只删头部已经画出来的那几个。
    (meta.at || []).forEach(function(nm){
      var needle = "[At 0(nickname: " + nm + ")]";
      var at = body.indexOf(needle);
      if(at >= 0) body = body.slice(0, at) + body.slice(at + needle.length);
    });
    body = body
      // 图片占位先保留，等地址和槽位一一对应后再原位换图。
      .replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
    var slots = body.split(new RegExp(marker + "(\\d+)\\u0000", "g"));
    slots = slots.map(function(t, i){
      return i % 2 ? t : String(t || "").replace(/\[图片\]/g, " ").replace(/[ \t]+\n/g, "\n").trim();
    });
    var bodyText = slots.filter(function(_, i){ return i % 2 === 0; }).join("\n").trim();
    // 用户 m13250 第 1 条：机器人卡片跟 user 消息同一版式——组内左列只放时间，
    // 正文在右列，字数气泡贴在正文末尾；@ 谁缩成正文顶上的一行小标签
    // （组头已经写着是哪个机器人，不必再在卡片头部堆一串徽章）。
    var ats = (meta.at || []).map(function(a){
      return "<span class='k at'>@" + esc(a) + "</span>";
    }).join("");
    var chip = (bodyText ? "<span class='chb count'>" + visLen(bodyText) + " 字</span>" : "") + (tailExtra || "");
    var hd = "";
    if(!grp){
      hd = "<span class='rq bot'>bot</span>" + (extra || "") + ats;
      hd += "<span class='k nm'>" + (dispNameHtml(meta.name, meta.gnick) || "机器人") + "</span>";
      if(meta.you) hd += "<span class='k you'>@你</span>";
      if(meta.ts) hd += "<span class='k weak'>" + esc(shortTs(meta.ts)) + "</span>";
      hd += "<span class='grow'></span>";
      if(meta.mid) hd += "<span class='id'>#" + esc(meta.mid.slice(0, 8)) + "</span>";
    }
    function botThumbs(list){
      var inner = list.map(function(u){
        var url = safeWebUrl(u);
        if(!url) return "";
        return "<span class='thumb' role='button' tabindex='0' data-img='" + esc(url) + "'" +
               " data-imgt='机器人消息配图'>" +
               "<img loading='lazy' decoding='async' src='" + esc(url) + "' alt='图片'" +
               " onerror=\"this.parentNode.classList.add('bad');this.parentNode.removeChild(this);\"></span>";
      }).join("");
      return inner ? "<div class='thumbs botpic'>" + inner + "</div>" : "";
    }
    // 正文仍按 bot-txt 折叠；字数气泡留在最后一段文字，不塞进尾随图片里。
    var bd = "", lastText = -1;
    slots.forEach(function(t, i){ if(i % 2 === 0 && t) lastText = i; });
    slots.forEach(function(t, i){
      if(i % 2){ bd += botThumbs([pics[Number(t)]]); return; }
      if(!t) return;
      var isLast = i === lastText;
      // 用户 m12463：折起来的时候字数气泡跟「展开/收起」排在同一行（.mc-tail），
      // 展开后气泡回到正文末尾，字数 / 收起 / 拉黑三个小标签一行读完。
      // 跟 bodyHtml 的阈值保持一致：机器人卡片的 CSS 是 3 行才折（用户 m12637）
      var folded = isLast && estLines(t) > 3;
      QQMD_TAIL = (isLast && !folded) ? chip : "";
      var h = bodyHtml(t, null, 0, "bot-txt", false, qqMdHtml);
      QQMD_TAIL = "";
      if(folded){
        var wrapped = h.replace(/(<span class='more'[^>]*>[^<]*<\/span>)$/, "<div class='mc-tail'>" + chip + "$1</div>");
        h = wrapped === h ? chipInto("", h, chip) : wrapped;
      }
      bd += h;
    });
    if(!bd) bd = bodyHtml("", pics.length ? null : "(空)", 0, "bot-txt");
    // 被拉黑 / 跳过这类消息的标签必须落在卡片里；正文为空或最后一段是图时，
    // QQMD_TAIL 没地方可插，补一个卡内小尾巴（用户 m10535）。
    if(tailExtra && bd.indexOf(tailExtra) < 0) bd += "<div class='mc-tail'>" + tailExtra + "</div>";
    bd = reminderLabels(m, mode) + bd;
    if(grp){
      if(ats) bd = "<div class='segh'>" + ats + "</div>" + bd;
      return "<div class='mc user botcard'><div class='mc-hd'>" +
             tsBlock(meta.ts || ts, true) + "</div><div class='mc-bd'>" + bd + "</div></div>";
    }
    return "<div class='mc user botcard'><div class='mc-hd'>" + hd + "</div>" +
           "<div class='mc-bd'>" + bd + "</div></div>";
  }

  // 用户 m12814：点引用块要能跳到被引用的那条，所以每条消息块都挂上自己的 message_id。
  // user 的 id 在拆段后的 meta.mid 里（一条可能拼了好几条群消息，全挂上）；
  // assistant 的 id 只在 <msg message_id="…"> 壳上，正文里没有单独字段。
  function midAttrOf(m, parts){
    var ids = [];
    (parts || []).forEach(function(p){
      var v = String((p && p.meta && p.meta.mid) || "").trim();
      if(v && ids.indexOf(v) < 0) ids.push(v);
    });
    if(!ids.length){
      var raw = String((m && (m.raw || m.text)) || "");
      var re = /<msg\b[^>]*\bmessage_id\s*=\s*["']([^"']+)["']/gi, mm;
      while((mm = re.exec(raw))){ if(ids.indexOf(mm[1]) < 0) ids.push(mm[1]); }
    }
    return ids.length ? (" data-mid='" + esc(ids.join(" ")) + "'") : "";
  }

  // Provenance comes only from the sidecar. Never scan ordinary text for tags.
  function reminderBadge(r, number){
    var source = typeof r.source === "string" ? r.source.trim() : "";
    var origin = r.kind === "framework" ? "框架" :
      (r.kind === "plugin" && source ? "插件注入 · <bdi>" + esc(source) + "</bdi>" : "来源未知");
    return "<span class='chb reminder-source'>" + (number ? number + " · " : "") + "系统提醒 · " + origin + "</span>";
  }
  function reminderLabels(m, mode){
    if(mode === "raw" || !Array.isArray(m.mdp_reminders) || m.role === "tool" || m.tool_call_id || isToolNoteMsg(m)) return "";
    var original = displayTextOf(m), text = String(m.text || "");
    var rows = m.mdp_reminders.filter(function(r){
      return r && typeof r.text === "string" && r.text.trim() &&
        (r.kind === "plugin" || r.kind === "framework" || r.kind === "unknown") &&
        (original.indexOf(r.text) >= 0 || text.indexOf(r.text) >= 0);
    });
    if(!rows.length) return "";
    // parseAssistant emits only the <msg> bodies. Render their recorded suffixes once.
    var assistant = mode === "pretty" && m.role === "assistant";
    return "<div class='reminder-labels'>" + rows.map(function(r, i){
      var badge = reminderBadge(r, rows.length > 1 ? i + 1 : 0);
      if(!assistant || (text.indexOf("</msg>") < 0 && text.indexOf(r.text) >= 0)) return badge;
      return "<div class='reminder-block'>" + badge + bodyHtml(r.text, "", 0, "rawtxt") + "</div>";
    }).join("") + "</div>";
  }
  // When a packed row is split, do not copy its sources onto every speaker.
  function remindersInPart(rows, text, whole){
    if(!Array.isArray(rows)) return;
    return rows.filter(function(r){
      return r && typeof r.text === "string" && text.indexOf(r.text) >= 0 &&
        whole.indexOf(r.text) === whole.lastIndexOf(r.text);
    });
  }
  // v20 G4：实时窗工具消息带的附图（media_refs / 展示投影）排成带编号角标的缩略图网格。
  function toolShownMediaOf(m){
    if(!m) return [];
    var src = null;
    if(Array.isArray(m.media_refs) && m.media_refs.length) src = m.media_refs;
    else if(m.display && Array.isArray(m.display.own_media) && m.display.own_media.length) src = m.display.own_media;
    else if(Array.isArray(m.orig_media) && m.orig_media.length) src = m.orig_media;
    else if(Array.isArray(m.media) && m.media.length) src = m.media;
    return src ? displayMedia(src, m.media_aliases) : [];
  }
  function toolMediaLabelsOf(m, list){
    var fromItems = list.map(function(it){
      if(!it || typeof it !== "object") return "";
      if(it.label) return String(it.label);
      if(it.num || it.number){
        var n = it.num || it.number;
        return (it.repeat ? "同图 #" : "图 #") + n;
      }
      return "";
    });
    if(fromItems.some(Boolean)) return fromItems;
    var txt = String((m && m.text) || "");
    if(!/〔(?:同)?图 #\d+〕/.test(txt)){
      try{ txt = rawParts(m && (m.raw_original != null ? m.raw_original : m.raw), null, m && m.media_aliases); }
      catch(e){ txt = ""; }
    }
    var out = [], re = /〔(同)?图 #(\d+)〕/g, hit;
    while((hit = re.exec(txt))) out.push((hit[1] ? "同图 #" : "图 #") + hit[2]);
    return out.length === list.length ? out : [];
  }
  function stripToolMediaTokens(text){
    return String(text == null ? "" : text)
      .replace(/〔同?图 #\d+〕/g, " ")
      .replace(/\[(?:Image attached|Image(?:\s*\d+)?|图片|image)\]|\[kira_image_ref\]/gi, " ")
      .replace(/[ \t]{2,}/g, " ")
      .replace(/[ \t]+\n/g, "\n").replace(/\n[ \t]+/g, "\n")
      .replace(/^\s+|\s+$/g, "");
  }
  function mcHtml(m, idx, mode, extra, preMeta, ts, grp, tailExtra, chipInCard){
    var role = m.role || "?";
    // 跨分钟回复必须使用回执本身的时间，不继承上一条触发消息；
    // 回执 raw 带 [HH:MM] 前缀，原文无前缀时还有数字发送时间 m.ts。
    if(role === "assistant"){
      var sentAt = null, atSources = [m.raw_original, m.raw];
      for(var ai = 0; ai < atSources.length && !sentAt; ai++){
        if(typeof atSources[ai] === "string")
          sentAt = atSources[ai].match(/^[[]([0-9]{1,2}:[0-9]{2})(?::[0-9]{2})?]/);
      }
      if(sentAt) m = Object.assign({}, m, {at:sentAt[1]});
      else if(!m.at && isFinite(Number(m.ts)) && Number(m.ts) > 0)
        m = Object.assign({}, m, {at:fmtTime(Number(m.ts)).slice(6, 11)});
    }
    var ex = extra || "";
    // mixed（对照档）要看到的就是原文，不能拿被转换过的展示文本充数
    var raw = (mode === "mixed") ? rawExactOf(m) : (m.text || "");
    if(mode === "mixed") raw = rawTrimTail(raw);
    if(mode === "pretty" && role === "assistant"){
      var numberedBody = stripSummaryIndex(raw);
      if(numberedBody !== raw){
        // Keep the timestamp for the assistant renderer and the original text for raw/mixed.
        raw = numberedBody.replace(/^(\[\d{1,2}:\d{2}\][ \t]*)?\[\s*对(?:当前聊天消息|以上聊天记录)的决策建议\s*\][ \t]*/, "$1");
        m = Object.assign({}, m, {text: raw});
      }
    }
    // v4.37（用户 m20164）：后端给每条 assistant 补 who = bot 显示名（樱井桃华），注记那几条
    // 也被补上了，而 name 才是「对当前聊天消息的决策建议」。对照档补名字时走 noteNameOf，
    // 不然原文头上会多一个 [樱井桃华]，跟原文模式对不上。
    // 工具回调的时间在 m.at 里（view_of 把 [HH:MM] 剥出去了），对照档不能拿
    // 上一条 user 的时间顶——异步工具的结果可能晚好几分钟。
    if(mode === "mixed" && role === "assistant" && !rawHasExact(m)) raw = botRawHead(raw, noteNameOf(m) || m.who || m.name || "",
      (isToolNoteMsg(m) && m.at) ? String(m.at) : ts);
    // v3.63（用户 m18492 图2）：对照档只渲染正文，工具调用那一整段（[tool_calls] … JSON）根本不在原文里，
    // 「原文 ↔ 美化」就核对不了工具参数。这里按请求页的原文格式补在正文末尾。
    if(mode === "mixed" && role === "assistant"){
      var tcLine = tcRawLine(m);
      if(tcLine) raw = (raw ? raw + "\n" : "") + tcLine;
    }
    if(mode === "mixed"){
      // 后端 chars 是展示正文口径，对照必须统计当前原文（含元数据与空白）。
      var rawChars = raw.length;
      // 组内（v2.91）：左列只有 46px，角色名 + 字数 + 「原文」挤进去会被截成
      // 「1 · assis」（用户 m32956 图3）。组内改成左列只放时间，这些标签
      // 挪到正文末尾一行小字。
      var mixNote = "<div class='mixnote'>" + esc(role) +
                    (role === "tool" && m.name ? " · " + esc(m.name) : "") +
                    (m.tools ? " · tool_calls ×" + m.tools : "") +
                    (m.tool_call_id ? " · " + esc(m.tool_call_id) : "") +
                    " · " + rawChars + " 字 · 原文</div>";
      var mixBody = rawHasExact(m) && m.raw_pictures ? rawTrimTail(rawExactOf(m, m.raw_pictures)) : null;
      if(mixBody != null && tcLine) mixBody = (mixBody ? mixBody + "\n" : "") + esc(tcLine);
      var mixedHtml = mixBody != null ? "<div class='mono rawtxt'>" + (mixBody || "(空)") + "</div>"
        : bodyHtml(raw, "(空)", 0, "rawtxt", true);
      if(m.source_mid) mixedHtml = "<div class='mixnote'>原消息 ID: " + esc(m.source_mid) + "</div>" + mixedHtml;
      if(grp){
        // 组内的这些标签由组头右侧的 .gh-note 显示（见 mixNoteOf），正文下面不再多一行
        return "<div class='mc " + esc(role) + "'><div class='mc-hd'>" + tsBlock(m.at || ts, true) + "</div>" +
               "<div class='mc-bd'>" + (role === "tool" || m.tool_call_id ? mixNote : "") + reminderLabels(m, mode) + mixedHtml + "</div></div>";
      }
      var hd = "<span class='rq " + esc(role) + "'>" + idx + " · " + esc(role) + "</span>" + ex +
               (m.tools ? "<span class='k'>tool_calls ×" + m.tools + "</span>" : "") +
               (m.tool_call_id ? "<span class='k'>" + esc(m.tool_call_id) + "</span>" : "") +
               "<span class='k'>" + rawChars + " 字</span><span class='grow'></span><span>原文</span>";
      return "<div class='mc " + esc(role) + "'><div class='mc-hd'>" + hd + "</div>" +
             "<div class='mc-bd'>" + reminderLabels(m, mode) + mixedHtml + "</div></div>";
    }
    var ownerDisplay = displayOf(m, m.media);
    // 用户 m21787 图3/图4：美化档显示聊天里原本那张图（后端按 message_id 回索引取的 orig_media）。
    // 只认调用方显式打的 origMedia 标记，请求快照那边照旧看模型侧那一份。
    if(mode === "pretty" && m.origMedia && ownerDisplay.orig && ownerDisplay.orig.length){
      // Trust explicit backend notctx/group flags instead of truncating by own.length.
      var _explicitNotctx = ownerDisplay.orig.some(function(it){
        return !!(it && (it.notctx || (it.group !== undefined && it.group !== null)));
      });
      var _sent = ownerDisplay.own.length;
      ownerDisplay.own = ownerDisplay.orig.map(function(it, i){
        return (it && it.notctx) || (!_explicitNotctx && _sent > 0 && i >= _sent)
          ? Object.assign({}, it, {notctx: 1}) : it;
      });
    }
    // 只收掉归属未知的原图回填；原生链已确认的自带图可能恰好与引用图相同，不能按路径删。
    if(!ownerDisplay.known && ownerDisplay.reply && ownerDisplay.reply.media && ownerDisplay.reply.media.length && ownerDisplay.own.length){
      var _qset = Object.create(null);
      ownerDisplay.reply.media.forEach(function(r){
        var _p = (typeof r === "string") ? r : String((r && (r.path || r.url)) || "");
        if(_p) _qset[_p] = 1;
      });
      var _ownKept = ownerDisplay.own.filter(function(r){
        var _p = (typeof r === "string") ? r : String((r && (r.path || r.url)) || "");
        return !(_p && _qset[_p]);
      });
      if(_ownKept.length !== ownerDisplay.own.length) ownerDisplay.own = _ownKept;
    }
    var neutralMedia = ownerDisplay.unassigned;
    // 只改视图副本；真实发送用的 legacy m.media 不动。
    m = Object.assign({}, m, { chars: displayCharCount(m, preMeta), media: ownerDisplay.own });
    if(role === "user"){
      // 用户 m11091 第 3 条：官方机器人的 markdown 消息整条折成一张机器人卡片
      if(isBotMarkdown(raw)) return botCardHtml(m, idx, mode, ts, ex, grp, tailExtra);
      // preMeta：外面已经把一条消息拆成多张卡时，直接用拆好的那段元数据
      var parts = preMeta ? [{ meta: preMeta, body: raw }]
                          : splitMetaAll(tidyBody(raw));
      if(!parts.length) parts = [{ meta: { ts: "", mid: "", name: "", uid: "", at: [] }, body: raw }];
      if(parts.length === 1){
        var p0 = parts[0], pm = Object.assign({}, p0.meta);
        if(ownerDisplay.known){
          var oldReply = pm.reply;
          pm.reply = ownerDisplay.reply ? Object.assign({}, oldReply && String(oldReply.id) === ownerDisplay.reply.id ? oldReply : {}, ownerDisplay.reply) : null;
          if(ownerDisplay.hasBody){
            var ownPart = splitMeta(tidyBody(ownBodyOf(m, p0.body)));
            pm.fwd = ownPart.meta.fwd; pm.card = ownPart.meta.card; pm.file = ownPart.meta.file;
            p0 = { meta: pm, body: ownPart.body };
          } else p0 = { meta: pm, body: stripReplyTokens(p0.body) };
        }
        parts = [p0];
      } else {
        // 一个聚合条目没有 per-mid 证据，不能把整份 own_media 认领到某一段。
        neutralMedia = uniqueOwnerMedia(ownerDisplay.own.concat(neutralMedia));
        m = Object.assign({}, m, { media: [] });
      }
      var p = parts[0];
      var h2 = "";
      // 组内（grp）：头像/名字/@ 已经在组头，这里只留时间（放正文左边）
      if(grp){
        // 组内：头像/名字在组头，左列只放时间（日期 + 时间两行，日期空着占位）
        h2 = tsBlock(parts.length === 1 ? p.meta.ts : "", true);
      } else {
      h2 = "<span class='rq user'>user</span>" + ex;
      // 多段时每条正文自带「时间 昵称」，头部再写第一段的只会误导（看着像整条都是那个人那条时间）
      if(parts.length > 1){
        // 头部不再重复时间/昵称（每段正文里已经有一行），改成列出这一段里出现过的人：
        // 只写「N 条消息」看不出是几个人说的（用户 m29241 图2）
        var names = [];
        parts.forEach(function(q){
          var nm2 = dispNameOf(q.meta.name, q.meta.gnick);
          if(nm2 && names.indexOf(nm2) < 0) names.push(nm2);
        });
        h2 += "<span class='k'>" + parts.length + " 条</span>";
        if(names.length){
          h2 += "<span class='k'>" + esc(names.slice(0, 4).join("、")) +
                (names.length > 4 ? " 等 " + names.length + " 人" : "") + "</span>";
        }
      } else {
        if(p.meta.ts) h2 += "<span class='k'>" + esc(shortTs(p.meta.ts)) + "</span>";
        var pn = dispNameHtml(p.meta.name, p.meta.gnick);
        if(pn) h2 += "<span class='k'>" + pn + "</span>";
        if(p.meta.you) h2 += "<span class='k you'>@你</span>";
      }
      if(m.chars) h2 += "<span class='k weak'>" + m.chars + " 字</span>";
      h2 += "<span class='grow'></span>";
      if(p.meta.mid) h2 += "<span class='id'>#" + esc(p.meta.mid.slice(0, 8)) + "</span>";
      }
      var bd2;
      // 字数做成紧贴正文末尾的小气泡（用户 m31639）
      if(parts.length === 1){
        // 转发卡里的图片归卡片，折叠时一起被裁掉；卡外不再重复画一遍
        // （用户 m01011 图2：缩略图露在卡片上面）。
        var fwdIn = isFwdBody(p.meta.fwd);
        // 引用只使用目标投影；本条已知自有图只进自己的 Forward/正文。
        var inQuote = null;
        // 归属未确认时，单段转发也把 unassigned 交给转发卡：否则视图副本的 m.media
        // 已被换成空数组，卡内只剩 🖼 占位，图片又落回卡外（用户 m17217）。
        // 归属未确认时优先用后端给的「这条转发的全部图」：模型侧只挂了前几张，
        // 用 unassigned 画卡会让最后几条只剩占位（用户 m00942 图1）。
        var fwdMedia = fwdIn ? (ownerDisplay.known ? ownerDisplay.own
          : ((ownerDisplay.all && ownerDisplay.all.length) ? ownerDisplay.all : ownerDisplay.unassigned)) : null;
        var fwdSlots = fwdIn && ownerDisplay.known ? ownerDisplay.slots : null;
        var fwdCard = fwdIn ? fwdHtml(p.meta.fwd, fwdMedia, fwdSlots) : "";
        // 卡已经把这些图收进去了，就不能再以「归属未确认的附件」在卡外画一遍。
        if(fwdCard && !ownerDisplay.known) neutralMedia = [];
        var partHtml = quoteHtml(p.meta.reply, null, p.raw || p.content || p.text) + fwdCard +
                       cardHtml(p.meta.card) + fileHtml(p.meta.file) + filesHtml(m.files);
        var hasPart = !!(p.meta.card || p.meta.fwd || p.meta.file ||
                         (m.files && m.files.length) || (m.media && m.media.length) || neutralMedia.length);
        var bodyTxt = tidyBody2(p.body, m.media && m.media.length);
        // Hide model-only hints and internal image/sticker labels in beautified mode.
        if(mode === "pretty") bodyTxt = stripModelHints(stripImgLabels(bodyTxt)); else if(fwdIn) bodyTxt = bodyTxt.replace(/〔(?:同)?图 #\d+〕/g, "").trim();
        // 用户本轮图1/图2：图片原来统一堆在正文前面，看着像「引用 → @ → 图 → 文字」。
        // 占位数和图片数正好对得上时，改成按占位在原文里的位置逐张插回去，
        // 于是美化后的顺序跟用户当初打的顺序一致。
        var inlPlan = (fwdIn || inQuote) ? null : planInlineMedia(bodyTxt, m.media, mode);
        // v3.62（用户 m18059 第 2 条）：这段的媒体块已经画出来了（缩略图或「已清理」占位），
        // 正文里的 [图片]/[表情] 占位按画出的张数吃掉，不再多一行纯文本。
        // 已经决定内联的那份不动占位，交给 renderInlineMedia 原位换图。
        // 中立附件仍不认领 owner；只抵消实际画出的占位，多出的和无附件人话保留。
        bodyTxt = stripMediaTags(bodyTxt, !inlPlan ?
          (!(fwdIn || inQuote) ? renderedThumbCount(m.media) : 0) + renderedThumbCount(neutralMedia) : 0);
        // v4.22（用户 m21783）：文件卡已经画出来了，正文里那行 [文件] 不再重复
        if(m.files && m.files.length) bodyTxt = bodyTxt.replace(/\[(?:文件|File attached)\]/gi, " ");
        // 卡片已经画出来了，正文里那段分享模板（【闲鱼】链接…标题…点击链接直接打开）
        // 再来一遍就是重复，剥掉；剥完没正文，也就不该再挂一个「N 字」（用户 m51324 图5）
        if(p.meta.card || p.meta.fwd || p.meta.file) bodyTxt = stripShareText(bodyTxt);
        // v3.69（用户 m21003 第 4 条）：正文画成抖音分享卡时，卡下面不再挂「N 字」。
        var dyBody = !!douyinCard(bodyTxt);
        // 正文里夹着 B 站分享链接时先抽成卡：留在 .mono 里它会掉到文字下面，
        // 还多挂一行「33 字」（用户 m13750 图：卡片在下面、不在右侧）。
        // 抽完正文没字了就只剩卡，跟纯分享卡那条长一个样；还有别的字就正文左、卡片右。
        var pulled = pullTextCards(bodyTxt);
        var canSide = !!(pulled && pulled.rest && !partHtml &&
                         !(m.files && m.files.length) && !(m.media && m.media.length));
        if(canSide){
          // v4.87（用户 m11323）：正文和卡片都换行靠左——正文在上、气泡贴着正文末尾，
          // 卡片另起一行顶格排在下面。以前是并排（chip-line tc），正文吃掉整行剩余宽度，
          // 卡片被挤到最右边，看着像飘走（用户 m11237）。
          bd2 = tailChip(bodyHtml(pulled.rest, null), grp ? (tailExtra || "") : "") + pulled.html;
        } else {
        if(pulled){
          partHtml = pulled.html + partHtml;
          bodyTxt = pulled.rest;
          if(!bodyTxt) hasPart = true;
          // 抽走分享卡之后正文已经变了，内联计划里的分段对不上，退回老排法。
          if(inlPlan) inlPlan = null;
        }
        var chipU = grp ? ((bodyTxt && m.chars && !dyBody ? "<span class='chb count'>" + m.chars + " 字</span>" : "") + (tailExtra || "")) : "";
        // 正文真空、又没有任何卡片/图片时，别只写「(空)」——说清楚是框架只给了元数据
        var bodyPart = inlPlan
          ? renderInlineMedia(inlPlan)
          : bodyHtml(bodyTxt, hasPart ? null : "(这条只有元数据，正文是空的)");
        // 无槽位的老附件无法恢复原始坐标：引用/卡片/已知正文优先，附图保守尾随。
        // 不把附图交给 tailChip，字数/待发标签仍紧贴文字末尾。
        var mediaAfter = ((fwdIn || inQuote) || inlPlan) ? "" : mediaHtml(m, mode);
        // 用户本轮图2：美化档里正文长到要「展开」的消息，图片放到正文前面；短消息保持先字后图。
        var mediaFirst = mode === "pretty" && !!mediaAfter && !partHtml &&
                         estLines(bodyTxt) > FOLD_LINES;
        bd2 = mediaFirst ? (mediaAfter + chipInto(partHtml, bodyPart, chipU, chipInCard))
                         : (chipInto(partHtml, bodyPart, chipU, chipInCard) + mediaAfter);
        }
      } else {
        // 多条拼在一起时，每条各自带一行「时间 昵称」，中间用虚线隔开。
        // 归属不明的图不硬塞给某一段；已知各段内容画完后再补一份，
        // 避免外图抢在引用/@正文前，也不把别人的图塞进引用里。
        // 例外（用户 m01680）：各段里图片占位的总数正好等于这条例消息的图片数时，
        // 说明这些占位就是这些图的出处，可以逐段认领——引用里的进那段的引用块，
        // 正文里的留在那段卡外；多一张少一张就认不准，退回原来的排法。
        var claims = null; // 无 per-mid 原生投影时，不能按 Reply/占位数认领媒体。
        var segMedia = parts.map(function(){ return { quote: null, own: null }; });
        bd2 = "";
        parts.forEach(function(q, qi){
          var lab = "";
          if(q.meta.ts) lab += "<span class='k'>" + esc(shortTs(q.meta.ts)) + "</span>";
          var qn = dispNameHtml(q.meta.name, q.meta.gnick);
          if(qn) lab += "<span class='k'>" + qn + "</span>";
          if(q.meta.you) lab += "<span class='k you'>@你</span>";
          var segOwn = segMedia[qi].own;
          // 用户 m03014 第 1 条：这一段本身是合并转发时，图片归转发卡（折叠时跟着藏起来），
          // 不再铺到那段卡外——多段消息里转发图片外漏就是这里漏的。
          var segFwd = isFwdBody(q.meta.fwd);
          var segOut = segFwd ? null : segOwn;
          var segHasImg = !!(segOut && segOut.length);
          // 用户本轮图1/图2：这一段自己的图也按段内 [图片] 占位的位置插回去。
          var segRaw = tidyBody2(q.body, claims ? segHasImg : (m.media && m.media.length));
          // Hide model-only hints and internal image/sticker labels in beautified mode.
          if(mode === "pretty") segRaw = stripModelHints(stripImgLabels(segRaw)); else if(segFwd) segRaw = segRaw.replace(/〔(?:同)?图 #\d+〕/g, "").trim();
          var segInl = planInlineMedia(segRaw, segOut, mode);
          var segBody = stripMediaTags(
            segRaw,
            (segHasImg && !segInl) ? segOut.length : 0);
          // 一条 user 里拼了十几条群消息时，字数要按「这一条」算，不能整条复用一个数
          // —— 三条 OK / 打游戏去 / 关闭所有浏览器 全显示 79 字（用户 m33994 图3）
          var segN = visLen(segBody);
          var segDy = !!douyinCard(segBody);
          var segChip = grp ? ((segN && !segDy ? "<span class='chb count'>" + segN + " 字</span>" : "") +
                              (qi === parts.length - 1 ? (tailExtra || "") : "")) : "";
          var segHasPart = !!(q.meta.card || q.meta.fwd || q.meta.file ||
                              segHasImg || (!claims && m.media && m.media.length) ||
                              (qi === 0 && m.files && m.files.length));
          bd2 += "<div class='seg'>" + (lab ? "<div class='segh'>" + lab + "</div>" : "") +
                 chipInto(quoteHtml(q.meta.reply, segMedia[qi].quote, q.raw || q.content || q.text) +
                          fwdHtml(q.meta.fwd, segFwd ? segOwn : null) + cardHtml(q.meta.card) +
                           fileHtml(q.meta.file) + (qi === 0 ? filesHtml(m.files) : ""),
                          (segInl ? renderInlineMedia(segInl)
                                  : bodyHtml(segBody, segHasPart ? null : "(这条只有元数据，正文是空的)")),
                          segChip, chipInCard) + (segInl ? "" : mediaHtml({ media: segOut }, mode)) + "</div>";
        });
        // 跨段归属不明时仍只画一份，放在已知各段之后，不插进任何引用里。
        if(!claims) bd2 += mediaHtml(m, mode);
      }
      bd2 += unassignedMediaHtml(neutralMedia, mode);
      return "<div class='mc user'" + midAttrOf(m, parts) + "><div class='mc-hd'>" + h2 + "</div>" +
             "<div class='mc-bd'>" + reminderLabels(m, mode) + bd2 + "</div></div>";
    }
    if(role === "assistant"){
      // 插件在发出去的那份上加了名字，这里把它拆成头部徽章，正文不再重复。
      // v2.34 起名字挪到 <msg …> 后面（<msg message_id="…">【桃华】 <text>…），
      // 老消息是整条开头的【桃华】、更老的写 [桃华]，几种都认，否则头部只剩「assistant」。
      var who = m.who ? String(m.who) : "", body = raw;
      // bot 自己说的话现在也带时间（后端 stamp_assistant_time 补的）：
      // <msg …>[00:47] [名字] <text>。时间提到头部去，不然会被当成名字
      // v2.70 起时间戳放到最前面（[00:47] <msg …>[名字] <text>），和 user 一个位置；
      // 老记录是 <msg …>[00:47] [名字]，两种都认
      // v4.90（用户 m00375 第 1 条）：bot 自己的时间要用这条消息自己的。
      // 以前只在 ts 为空时才采用，而调用方传进来的是「上一条 user 消息的时间」，
      // 于是 16:09 发出的回复被标成 16:01，看着像跟 user 同步。
      // 注记的时间后端剥进了 m.at（正文里没有前缀），回复的时间还在正文开头，两种都认。
      if(m.at) ts = String(m.at);
      var tm0 = body.match(/^\[(\d{1,2}:\d{2})\]\s*(<msg\b[^>]*>)\s*/);
      if(tm0){ ts = tm0[1]; body = tm0[2] + body.slice(tm0[0].length); }
      else {
        var tm = body.match(/^(<msg\b[^>]*>)\s*\[(\d{1,2}:\d{2})\]\s*/);
        if(tm){ ts = tm[2]; body = tm[1] + body.slice(tm[0].length); }
        else {
          var tm2 = body.match(/^\[(\d{1,2}:\d{2})\]\s*/);
          if(tm2){ ts = tm2[1]; body = body.slice(tm2[0].length); }
        }
      }
      var pm = who ? null : body.match(/^【([^】]{1,24})】\s*/);
      if(pm){ who = pm[1]; body = body.slice(pm[0].length); }
      else if(!who){
        var pm2 = body.match(/^(<msg\b[^>]*>)\s*(?:\[([^\]\n]{1,24})\]|【([^】\n]{1,24})】)\s*/);
        // <msg …> 要留着：parseAssistant 按它切段，剥掉就整条都不认了
        if(pm2){ who = pm2[2] || pm2[3]; body = pm2[1] + body.slice(pm2[0].length); }
      }
      // 组内：字数做成紧贴正文末尾的小气泡（用户 m31639）。工具次数不挂这里了——它数的是
      // 这一段对话用了几次工具，所以挪到组头名字后面（用户 m17212 图1）。
      // 用户 m21297 图2/图3：工具回调是「先一句提示、后面跟图」。以前媒体块先拼进 bd，
      // 卡片就成了图在上、字在下；工具回调改成正文在前、图在后（其它 assistant 不动）。
      var toolNote = isToolNoteMsg(m);
      var toolMedia = toolNote ? mediaHtml(m, mode) : "";
      var segs = parseAssistant(body), bd = toolNote ? "" : mediaHtml(m, mode);
      // 用户 m33333：整条只有一张表情时，美化档只留图，不再显示「[表情包] 编号N（…）」那行字，
      // 字数气泡也一起收掉；带文字的消息照旧，图没了由缩略图自己的兜底文字顶上来。
      var stickerOnly = mode === "pretty" && !!stickerIdOf(m) && segs.length === 1 &&
        /^\s*(?:\[\d{1,2}:\d{2}\]\s*)?\[表情包\]\s*编号\s*\d+/.test(String(segs[0].text || ""));
      // v3.69（用户 m21003 第 4 条）：正文是抖音分享卡时不挂「N 字」
      var dyAsst = !!douyinCard(body) || segs.some(function(x){ return !!douyinCard(x.text); });
      var chipA = grp ? ((m.chars && !dyAsst && !stickerOnly ? "<span class='chb count'>" + m.chars + " 字</span>" : "") +
                         (tailExtra || "")) : "";
      segs.forEach(function(s, si){
        if(stickerOnly) return;
        var em = s.emojis.map(function(x){ return emojiHtml(x); }).join("");
        // 表情要贴在正文那一行的末尾：bodyHtml 给的是 <div class='mono'>，
        // 直接拼在后面会掉到下一行独占一行（用户 m33778 图8）。tailChip 正好插在 </div> 前。
        bd += "<div class='seg'>" +
              // 整段只有一个表情、没有文字时别补「(空)」，否则渲染成「(空) 😘」（用户 m24522 图4）
              tailChip(tailChip(bodyHtml(s.text, (s.emojis && s.emojis.length) ? null : "(空)", 0, "", true), em),
                       si === segs.length - 1 ? chipA : "") + "</div>";
      });
      // v3.58（用户 m16875 图2）：这条消息的工具调用原来画在卡片里一遍、卡片外又补一遍，
      // 同一条消息出现两套「调用 search · 搜索 …」。现在只在正文末尾画一次。
      var tcl = tcOf(m);
      if(!bd && !(toolNote && toolMedia)) bd = m.tools
        ? (tcl.length ? "" :
           "<span class='dim'>（这一步调用了 " + m.tools + " 个工具，没有文本输出）</span>")
        : bodyHtml(body, "(空)", 0, "", true);
      if(grp && !segs.length) bd = tailChip(bd, chipA);
      if(tcl.length) bd += "<div class='tcall-wrap'>" + toolCallList(tcl) + "</div>";
      // 工具回调的图排在提示后面（用户 m21297 图2/图3：先提示、后图）
      if(toolNote) bd += toolMedia;
      bd += unassignedMediaHtml(neutralMedia, mode) + reminderLabels(m, mode);
      if(grp){
        // 组内：名字在组头，左列只放时间；时间从正文里剥出来了（ts 变量）
        // v3.60（用户 m17581 第 5 条）：这一条只有工具调用、没有正文时打上 callonly，
        // 让左列时间跟「调用 …」那行对齐（CSS 里调 3px）。
        var callOnly = (!segs.length && tcl.length) ? " callonly" : "";
        return "<div class='mc assistant" + callOnly + "'" + midAttrOf(m, null) + "><div class='mc-hd'>" + tsBlock(ts, true) + "</div>" +
               "<div class='mc-bd'>" + bd + "</div></div>";
      }
      var h3b = "<span class='rq assistant'>" + esc(who || "assistant") + "</span>" + ex +
               (ts ? "<span class='k ts'>" + esc(ts) + "</span>" : "") +
               (m.tools ? "<span class='k'>工具调用 ×" + m.tools + "</span>" : "") +
               (segs.length > 1 ? "<span class='k'>" + segs.length + " 段</span>" : "") +
               (m.chars ? "<span class='k weak'>" + m.chars + " 字</span>" : "") + "<span class='grow'></span>";
      return "<div class='mc assistant'" + midAttrOf(m, null) + "><div class='mc-hd'>" + h3b + "</div><div class='mc-bd'>" + bd + "</div></div>";
    }
    var tj = (role === "tool") ? tryJson(raw) : {ok:false};
    var jk = "";
    if(tj.ok){
      var isRes = !!toolResultHtml(tj);
      jk = Array.isArray(tj.v)
        ? "<span class='k'>" + (isRes ? (tj.v.length + " 条结果") : ("JSON · " + tj.v.length + " 项")) + "</span>"
        : "<span class='k'>JSON · " + Object.keys(tj.v).length + " 个键</span>";
    }
    var toolShown = (role === "tool" && mode === "pretty") ? toolShownMediaOf(m) : [];
    if(role === "tool" && mode === "pretty" &&
       (String(m.name || "") === "spawn_agent" || toolShown.length)) jk = "";
    // 工具返回一句话就是报错的，标出来，别跟正常结果长得一样
    var failed = (role === "tool") && !tj.ok && /失败|错误|error|failed|unable|exception/i.test(String(raw).slice(0, 80));
    var h4 = "<span class='rq " + esc(role) + "'>" + esc(role) + "</span>" +
             (m.name ? "<span class='tname'>" + esc(m.name) + "</span>" : "") + ex +
             (failed ? "<span class='k bad'>失败</span>" : "") + jk +
             (m.tool_call_id ? "<span class='id'>" + esc(shortId(m.tool_call_id)) + "</span>" : "") +
             (m.chars ? "<span class='k weak'>" + m.chars + " 字</span>" : "") + "<span class='grow'></span>";
    // system 段（动态段、系统提示词）原来当纯文本铺，标题、列表、粗体都不渲染
    // （用户 m33400 图4：「## 核心记忆 (Core Memory)」原样躺着）。这里走 mdLite。
    var body4 = "";
    if(role === "system"){
      body4 = "<div class='mdbox'>" + mdLite(raw) + "</div>";
    } else if(role === "tool" && mode === "pretty"){
      var toolReceipt = "";
      if(String(m.name || "") === "spawn_agent" && typeof spawnReceiptHtml === "function"){
        toolReceipt = spawnReceiptHtml(raw, {chars:m.chars, tool_call_id:m.tool_call_id});
      }
      if(toolShown.length){
        var mediaGrid = thumbsHtml(toolShown, toolMediaLabelsOf(m, toolShown));
        if(toolReceipt){
          body4 = toolReceipt + mediaGrid;
        } else {
          var cleanToolText = stripToolMediaTokens(raw);
          body4 = (cleanToolText ? toolBodyHtml(cleanToolText, tryJson(cleanToolText)) : "") + mediaGrid;
        }
      } else if(toolReceipt){
        body4 = toolReceipt;
      } else {
        body4 = toolBodyHtml(raw, tj);
      }
    } else {
      body4 = toolBodyHtml(raw, tj);
    }
    if(role === "system" && grp) h4 = "";
    return "<div class='mc " + esc(role) + (failed ? " fail" : "") + "'><div class='mc-hd'>" + h4 + "</div>" +
           "<div class='mc-bd'>" + reminderLabels(m, mode) + body4 + "</div></div>";
  }

  // 原文内容：content 是什么就给什么。多模态数组照样按原样序列化，
  // 不展开、不替换成可读文本（用户 m22917）。
  // 老记录没有 user_prompt_parts（v2.49 之前）：本轮那串其实是一条条消息用
  // 换行拼起来的，按 [HH:MM] [message_id: ...] 的起点重新切开。原文模式是用来
  // 检查请求上下文的，必须一条条摆出来，不能拼回一整坨（用户 m24996）。
  function splitIncoming(text){
    var t = String(text == null ? "" : text);
    if(!t.trim()) return [];
    var re = /\[\d{1,2}:\d{2}\]\s*\[message_id:/g;
    var cuts = [], m;
    while((m = re.exec(t)) !== null){ cuts.push(m.index); }
    if(cuts.length <= 1) return [t];
    var out = [];
    if(cuts[0] > 0){
      var pre = t.slice(0, cuts[0]);
      if(pre.trim()) out.push(pre);
    }
    for(var i = 0; i < cuts.length; i++){
      var end = (i + 1 < cuts.length) ? cuts[i + 1] : t.length;
      var one = t.slice(cuts[i], end).replace(/[\s]+$/, "");
      if(one.trim()) out.push(one);
    }
    return out;
  }

  // Keep textual fields readable without serializing embedded media or byte buffers.
  function safePartValue(key, value){
    if(/(?:base64|b64_json|binary|bytes|audio_data|image_data|video_data)/i.test(key) ||
       (typeof ArrayBuffer !== "undefined" && (ArrayBuffer.isView(value) || value instanceof ArrayBuffer))) return "[媒体数据]";
    if(key === "data" && ((Array.isArray(value) && value.length && value.every(function(n){return typeof n === "number";})) || (typeof value === "string" &&
       (/image|audio|video|file|buffer|base64/i.test(this.type || this.mime || this.media_type || "") ||
        /^[a-z0-9+/=_-]{64,}$/i.test(value))))) return "[媒体数据]";
    if(typeof value === "string" && /^(?:data|blob|payload|content|url)$/i.test(key) &&
       value.length > 1024 && /^[a-z0-9+/=_-]+$/i.test(value)) return "[媒体数据]";
    if(typeof value === "string" && /(?:data:[^,\s]*;base64,|base64:\/\/)/i.test(value))
      return value.replace(/(?:data:[^,\s]*;base64,|base64:\/\/)[a-z0-9+/=_-]*/gi, "[媒体数据]");
    return value;
  }
  function safePartText(part){
    if(!part || typeof part !== "object") return String(safePartValue("", part) ?? "");
    if(typeof part.text === "string" && part.text.trim() && part.text.trim() !== "[" + part.type + "]") return safePartValue("text", part.text);
    if(typeof part.content === "string" && part.content.trim()) return safePartValue("content", part.content);
    try { return JSON.stringify(part, safePartValue); } catch(e){ return "（无法读取的消息片段）"; }
  }

  function rawContent(c){
    if(typeof c === "string") return c;
    if(c === null || c === undefined) return "";
    try { return JSON.stringify(c, safePartValue, 2); } catch(e){ return safePartText(c); }
  }

  // 原文块：一个标题 + 一个等宽 pre，不加任何装饰
  var rawSeq = 0;
  // subHtml：④ 的统计想做成小胶囊，纯文本的 sub 表达不了。三档的 ④ 头必须一样
  // （用户 m33400 图1~3：美化有胶囊、原文只有一句话，说好统一结果还是两样）。
  function rawBlock(id, title, sub, text, cls, subHtml){
    var content = typeof text === "function" ? rawTrimTail(text()) : esc(rawTrimTail(text));
    return rawSection(id, title, sub, "<pre class='rawblk" + (cls ? " " + cls : "") + "'>" + content + "</pre>", subHtml);
  }
  function rawSection(id, title, sub, html, subHtml){
    // v5.x（图8）：原文档、对照档、美化档的 ①–⑥ 共用同一种整条可点 <details> 卡片。
    // 左侧序号标题 + 灰色副标题/胶囊 + 右侧柔和蓝字操作，整条 summary 都能点开。
    var meta = subHtml || (sub ? "<span class='dim'>" + esc(sub) + "</span>" : "");
    return recordSecFoldHtml(id, title, meta, html);
  }

  // QQ 表情 id 与 qzone 表情图编号差 100（e100 = id 0 = 微笑，实测对得上）。
  // 图挂了就退回文字，别让一条消息因为网络问题变成空白。
  function emojiHtml(id, name){
    var n = parseInt(id, 10);
    // 图挂了只显示 [表情]：带上 id 的「[表情21]」比原文的 [Emoji 21] 还难看
    var label = name ? ("表情·" + esc(name)) : "表情";
    // v3.25：原来上限写死 400，群里的新表情 id 常常过 400（实测 427），
    // 一过界就直接退成文字「[表情]」，看着就是没渲染。
    if(!isFinite(n) || n < 0 || n > 999){
      return "<span class='emoji'>[" + label + "]</span>";
    }
    // v4.41（用户 m24522 图4）：老版 qzone 小黄脸太旧，先取新版表情库
    // （gitee 上的新版 QQ 小黄脸，文件名就是表情 id：id 4 @2x.gif 就是「得意」，
    // 和 qzone 的 e104.gif 是同一张脸的新画法，实测对得上）。
    // v4.49（用户 m25038 第 5 项）：直连 gitee 会被防盗链挡成 403（实测），页面永远掉到
    // 老版 qzone 小黄脸。改走插件自己的 /emoji 代理：后端取一次、缓存到 media_cache/emoji/。
    // v4.52（用户 m16262 图4）：后端现在也覆盖 288 以后的新脸（344 大怨种走 QFace），
    // 老版 qzone 只有 0~211 这些老脸跟 QQ 编号差 100；再往上 e{id+100} 是另一套图，
    // 344 会退回 e344「面无表情」——画错脸比不画还糟，所以只给老脸留这条退路。
    var NEW_SRC = API + "/emoji?id=" + n;
    var oldFace = n <= 211;
    var fb1 = oldFace ? ("https://qzonestyle.gtimg.cn/qzone/em/e" + (n + 100) + ".gif") : "";
    var fb2 = oldFace ? ("https://qzonestyle.gtimg.cn/qzone/em/e" + n + ".gif") : "";
    return "<span class='emoji'><img class='em-img' loading='lazy' alt='" + label + "'" +
           " src='" + NEW_SRC + "' data-fb='" + fb1 + "' data-fb2='" + fb2 + "'" +
           " onerror=\"var f=this.dataset;if(!f.tried1&&f.fb){f.tried1='1';this.src=f.fb;}else if(!f.tried2&&f.fb2){f.tried2='1';this.src=f.fb2;}else{this.parentNode.classList.add('miss');}\"" +
           " onload=\"this.parentNode.classList.remove('miss')\">" +
           "<span class='em-txt'>[" + label + "]</span></span>";
  }

  // 一条 user 消息里往往拼着十几条群消息（框架把同一批进来的消息合成一条）。
  // 拆成一张卡一条，卡片头各自显示自己的时间与昵称——不拆的话头部只能写
  // 「11 条消息」，里面谁说的全靠正文里的中括号，既难读又容易看错。
  // 决策层给每条待发消息打的标（v2.26）：这一条最后算不算进积攒
  // 后端 media_kind() 给的是英文类型名，直接印出来就是「待发 image」（用户 m33778 图6）
  var MEDIA_LABEL = { image: "图片", record: "语音", sticker: "表情", video: "视频", file: "文件", emoji: "表情", link_card: "视频卡片" };

  var MARK_LABEL = {
    counted: "计入", burst: "连发", short: "太短", direct: "直达",
    rest: "休息", backoff: "退避", quota: "配额", private: "私聊", bot: "我",
    filtered: "过滤", file: "文件"
  };
  var MARK_CLASS = {
    counted: "ok", direct: "ok", private: "ok", bot: "ok",
    burst: "no", short: "no", rest: "no", backoff: "no", quota: "no",
    // 用户 m05993 第 2 条：「过滤」单独一个 flt 类，用琥珀色高亮，跟连发/太短那些灰标区分开。
    filtered: "flt", file: "no"
  };
  // ---- 按发言人分组（v2.80）----
  // 之前按 role 分组：连续几条 assistant 并一块没问题，但 user 那边一条消息里
  // 常拼着好几个人，按 role 并会把不同人塞进一组、组头只剩一个名字（用户 m31526 图2）。
  // 分组键改成 role + 发言人，组头只留一份「圆形头像 + 名字」。
  function whoOf(m){
    if(!m) return "";
    // v4.32：注记名称优先于兼容接口补上的默认 Bot 姓名，只改展示名。
    if(m.role === "assistant" && noteNameOf(m) === DEC_NOTE_NAME) return DEC_NOTE_NAME;
    // v3.94（用户 m08398 图2）：后端补进来的那条决策记录带 who（「对当前聊天消息的决策建议」），
    // 以前只有 assistant 分支认它，插在用户消息堆里时会退回拿正文首段当名字。
    if(m.who) return String(m.who).trim();
    if(m.role === "assistant"){
      if(m.who) return String(m.who).trim();
      var t = String(rawOf(m) || "");
      var pm = t.match(/^【([^】]{1,24})】/);
      if(pm) return pm[1].trim();
      var pm2 = t.match(/^(?:\[\d{1,2}:\d{2}\]\s*)?<msg\b[^>]*>\s*(?:\[([^\]\n]{1,24})\]|【([^】\n]{1,24})】)/);
      if(pm2) return (pm2[1] || pm2[2]).trim();
      return "";
    }
    if(m.role === "user"){
      var parts = splitMetaAll(tidyBody(m.text || ""));
      if(parts.length && parts[0].meta && parts[0].meta.name) return String(parts[0].meta.name).trim();
      var pm3 = String(rawOf(m) || "").match(/\[user_nickname:\s*([^,\]\n]{1,32})/);
      return pm3 ? pm3[1].trim() : "";
    }
    return "";
  }
  // 用户本轮（G3）：群名片（group_nickname）只用于展示，不参与分组键、也不进拉黑名单。
  // 取不到就返回空串，展示名退回纯昵称（旧文本行为完全不变）。
  function gnickOf(m){
    if(!m) return "";
    var g0 = String(m.gnick || "").trim();
    if(g0) return g0;
    if(m.role !== "user") return "";
    var parts = splitMetaAll(tidyBody(m.text || ""));
    if(parts.length && parts[0].meta && parts[0].meta.gnick) return String(parts[0].meta.gnick).trim();
    return gnickOfRaw(rawOf(m));
  }
  function uidOf(m){
    if(!m || m.role !== "user") return "";
    var parts = splitMetaAll(tidyBody(m.text || ""));
    if(parts.length && parts[0].meta && parts[0].meta.uid) return String(parts[0].meta.uid).trim();
    // 兜底：真实格式是「[user_nickname: 某, user_id: 123]」，user_id 前面没有独立的「[」。
    var pm = String(rawOf(m) || "").match(/user_id:\s*(\d{3,})/);
    return pm ? pm[1] : "";
  }
  function youOf(m){
    if(!m || m.role !== "user") return false;
    var parts = splitMetaAll(tidyBody(m.text || ""));
    return !!(parts.length && parts[0].meta && parts[0].meta.you);
  }
  function multiOf(m){
    if(!m || m.role !== "user") return false;
    return splitMetaAll(tidyBody(m.text || "")).length > 1;
  }
  function groupKeyOf(m, idx){
    if(!m) return "";
    // 用户 m09986 第 3 条：插件注入段一条一张卡，不跟前后聊天消息并组。
    if(m.seg) return "seg#" + idx;
    var r = m.role || "?";
    if(r !== "user" && r !== "assistant") return r + "#" + idx;
    // 一条消息里拼着好几个人的，不跟前后合并（里面各段自己带名字）
    if(multiOf(m)) return r + "#multi" + idx;
    // 用户 m05124 第 3 条：决策注记一条算一组。它们的发言人全都叫「对当前聊天消息的决策建议」，
    // 按发言人分组会把上一次和这一次的判定并进同一张卡（图3 那样「两次判定并排」），
    // 看着像同一次判了两遍。注记是「那一次」的结论，本来就该一条一张卡。
    if(r === "assistant" && noteNameOf(m) === DEC_NOTE_NAME) return "note#" + idx;
    // 用户本轮（G3）：分组键只用纯昵称（whoOf），群名片变化不能把同一个人拆成两组。
    return r + "|" + whoOf(m) + "|" + uidOf(m);
  }
  // 圆形头像：user 有 QQ 号就走 qlogo，assistant 没有就用名字首字
  function avatarFor(role, who, uid){
    var ch = String(who || "").trim().slice(0, 1) || (role === "assistant" ? "A" : "U");
    var img = "";
    // bot 自己的 QQ 号框架不给插件，只能设置里手填（schema.bot_qq），拿不到就退回首字圆
    var qq = (role === "assistant") ? String(window.__BOT_QQ || "") : String(uid || "");
    if(/^\d{4,}$/.test(qq)){
      img = "<img class='gh-img' loading='lazy' referrerpolicy='no-referrer' alt='' src='https://q1.qlogo.cn/g?b=qq&nk=" +
            encodeURIComponent(qq) + "&s=100' onload=\"this.parentNode.classList.add('hasimg')\" onerror=\"this.remove()\">";
    }
    return "<span class='gh-av " + (role === "assistant" ? "bot" : "u") + "'>" +
           "<span class='gh-ch'>" + esc(ch) + "</span>" + img + "</span>";
  }
  // 对照档每条消息的「角色 · 字数 · 原文」标签。v2.91 把它从挤爆的左列挪到了
  // 正文下面一行，用户 m33400 图5 又说那样不紧凑 —— 改成挂到组头名字右边，
  // 一组只占一次，正文下面不再多一行。
  function mixNoteOf(m){
    var role = m.role || "?";
    return esc(role) +
           (m.tools ? " · tool_calls ×" + m.tools : "") +
           (m.tool_call_id ? " · " + esc(m.tool_call_id) : "") +
           " · " + rawExactOf(m).length + " 字 · 原文";
  }

  // Only active, session-effective users belong here; old entries default to full block.
  var UBLK = Object.create(null);
  // 用户 m07157：用户黑名单总开关。关掉时窗口页不画「拉黑」按钮、也不折叠，
  // 名单本身还在（设置页照常能看能解黑），只是不再剔除消息。
  var UBLK_ON = true;
  var UBLK_OPEN = {};   // uid -> 1，这一组被手动展开了
  var ublkSid = null, ublkAt = 0;
  function ublkFill(d){
    var m = Object.create(null);
    ((d && d.items) || []).forEach(function(it){
      var u = String((it && it.uid) || "").trim();
      if(u) m[u] = it.mode === "reference" ? "reference" : "block";
    });
    // 名单没变就别重画：窗口每 5 秒重画一次，白重画会打乱首屏计数和滚动位置。
    var on = !(d && d.enabled === false);
    var changed = (on !== UBLK_ON) || Object.keys(m).length !== Object.keys(UBLK).length;
    if(!changed){ for(var k in m){ if(UBLK[k] !== m[k]){ changed = true; break; } } }
    UBLK_ON = on;
    UBLK = m;
    return changed;
  }
  // Reference is a per-message fact: do not mark messages kept from before the change.
  function ublkMode(uid, row, meta){
    if(row && row.skip && row.skip_reason === "blacklist") return "block";
    if((row && row.blacklist_mode === "reference") || (meta && meta.reference)) return "reference";
    if(row && row.raw && (!meta || row.raw !== row.text)){
      var raw = displayTextOf(row);
      if(raw.indexOf(UBLK_HINT) >= 0 && splitMeta(raw).meta.reference) return "reference";
    }
    return UBLK_ON && uid && UBLK[uid] === "block" ? "block" : "";
  }
  // 用户 m13254：窗口接口现在自带名单，首屏（含 sessionStorage 直出）就能折叠，
  // 不会先按「谁都没拉黑」画一遍、等名单接口回来再折起来。
  function ublkApply(payload, sid){
    if(!payload || !payload.ok) return false;
    var changed = ublkFill(payload);
    if(sid) ublkSid = sid;
    ublkAt = Date.now();   // 30 秒内不再单独拉一次
    return changed;
  }
  // 名单按会话缓存 30 秒：窗口每 5 秒重画一次，不能每次都打接口；
  // 但设置页那边刚拉黑的人，切回来最多半分钟就能看到。
  // 用户 m03586：组头先画占位符（\u0001），整组画完才知道用了几次工具，这里统一补上。
  // 窗口 / ② 历史 / ③ 本轮 三处 flush 都走这里——③ 以前自己拼组头、漏了替换，
  // 控制字符被浏览器画成一个像 0 的方块，每条组头都显示「工具 ×0」。
  function grpToolsChip(head, n){
    if(!head) return "";
    return n > 0 ? head.replace("工具 ×\u0001", "工具 ×" + n)
                 : head.replace("<span class='chb'>工具 ×\u0001</span>", "");
  }
  function grpHeadHtml(role, who, uid, you, note, tools, forcedBlk, gnick, openKey){
    // 用户本轮（G3）：组头显示「昵称 · 群昵称」；who 本身仍是纯昵称（分组键、拉黑名单都用它）。
    // 用户 m03205：群昵称单独上色（.gnick），跟昵称区分开；who 仍是纯昵称。
    // 用户 m15963 第 2 条：私聊消息宿主不给昵称（messages.sender_name 是空串），
    // whoOf 取不到名字时以前一律显示灰字 user。这里退回 QQ 号，再退回会话显示名，
    // 至少能看出「是谁」——后端 raw_line_of 也会补昵称，这层是旧数据的兜底。
    var nm = who ? dispNameHtml(who, gnick)
      : (role === "assistant" ? "assistant"
        : (role === "user" ? esc(uid || displayName(curSid)) : "user"));
    var decName = role === "assistant" && who === DEC_NOTE_NAME;
    var tcChip = (tools === 0 || tools === null || tools === undefined || tools === "") ? ""
      : "<span class='chb'>工具 ×" + tools + "</span>";
    var blkChip = "";
    if(role === "user"){
      var mode = forcedBlk || ublkMode(uid);
      if(mode){
        blkChip = "<span class='gh-blk on'>已拉黑</span>";
        if(mode !== "reference"){
          var bkey = openKey || uid;
          blkChip += "<button type='button' class='gh-exp' data-blk-exp='" + esc(bkey) + "'>" +
                     (UBLK_OPEN[bkey] ? "折叠" : "展开") + "</button>";
        }
      } else if(UBLK_ON && uid && !UBLK[uid]){
        blkChip = "<button type='button' class='gh-blk' data-blk-uid='" + esc(uid) +
                  "' data-blk-name='" + esc(who || "") + "'>拉黑</button>";
      }
    }
    return "<div class='mgrp-hd'>" + avatarFor(role, who, uid) +
           "<span class='gh-info'><span class='gh-nm" + (decName ? " dec-name" : "") + "'>" + nm + "</span>" + blkChip + tcChip +
           (you && VIEW !== "mixed" ? "<span class='k you'>@你</span>" : "") +
           (note ? "<span class='gh-note'>" + note + "</span>" : "") +
           "</span></div>";
  }

  // Keep disclosure state per view and record, not by chat position or sender.
  var contextOpen = new Set();
  function contextIdentity(text){
    var s = String(text || ""), h = 2166136261;
    for(var i = 0; i < s.length; i++) h = Math.imul(h ^ s.charCodeAt(i), 16777619);
    return s.length + "-" + (h >>> 0).toString(36);
  }
  function rememberContextFold(key, open){
    if(!key) return;
    if(!open){ contextOpen.delete(key); return; }
    contextOpen.add(key);
    if(contextOpen.size > 256) contextOpen.delete(contextOpen.values().next().value);
  }
  function bindContextFolds(root, scope){
    var seen = Object.create(null);
    Array.prototype.forEach.call(root.querySelectorAll("[data-context-fold]"), function(node){
      var id = node.getAttribute("data-context-fold");
      seen[id] = (seen[id] || 0) + 1;
      var key = JSON.stringify([ctxSid, VIEW, scope, id, seen[id]]);
      if(node.getAttribute("data-fold") != null){
        node.contextKey = key;
        if(contextOpen.has(key)) toggleFold(node);
        return;
      }
      node.open = contextOpen.has(key);
     node.ontoggle = function(){
       if(node.isConnected === false) return;
       rememberContextFold(key, node.open);
        if(node.open){
          // 展开后要立刻补量：摘要/转发卡高度、引用缺图、工具定义 JSON（懒加载）都可能在折叠体内。
          settleFolds(node);
          if(typeof fitForwardCards === "function") fitForwardCards(node);
          if(typeof fillQuoteMiss === "function") fillQuoteMiss(node);
          if(typeof fillRecordToolCalls === "function") fillRecordToolCalls(node);
        }
     };
    });
  }
 function contextFoldHtml(id, summary, body, cls){
   return "<details class='mgrp context-fold " + cls + "' data-context-fold='" + esc(id) + "'>" +
     "<summary>" + summary + "<span class='context-action'><span>展开</span><span>收起</span></span></summary>" + body + "</details>";
 }
  // 记录详情 ①–⑥ 的统一段落卡：与截图 8 顶部「第 1 次 · 8 个工具 ... 展开」同一副样子。
  // summary 里：左侧小三角由 ::before 画，粗体序号标题 + 灰色副标题/胶囊，右侧「展开 / 收起」。
  function recordSecFoldHtml(id, title, metaHtml, bodyHtml){
    return "<details class='mrgp context-fold record-sec-fold' data-context-fold='" + esc(id) + "'>" +
      "<summary><span class='record-sec-title'>" + esc(title) + "</span>" + (metaHtml || "") +
      "<span class='context-action'><span>展开</span><span>收起</span></span></summary>" +
      "<div class='scroll record-sec-body'>" + (bodyHtml || "") + "</div></details>";
  }
  function contextMedia(m){
    var originals = m.raw_original == null ? m.content : m.raw_original;
    var items = [].concat(m.media || [], m.media_refs || []);
    if(!items.length && m.display) items = [].concat(m.display.own_media || [], m.display.unassigned_media || []);
    if(!items.length && Array.isArray(originals)){
      items = originals.filter(function(p){
        return p && /^(?:kira_image_ref|image|input_image|image_url)$/.test(p.type) && p.path;
      });
    }
    return uniqueOwnerMedia(displayMedia(items, m.media_aliases)).filter(function(p){
      var path = typeof p === "string" ? p : p && p.path;
      return p && (p.missing || (path && !/^(?:data|base64|javascript):/i.test(path)) || /^https?:\/\//i.test(p.url || "")) &&
        (!p.url || /^https?:\/\//i.test(p.url));
    });
  }

  function subagentReturnCardHtml(m, part, idx, mode, rawOverride){
    var body = safePartValue("text", String(part.body == null ? "" : part.body));
    var card = {role:"system",text:body,raw:part.raw,chars:body.length,media:contextMedia(m),
                display:snapshotDisplay(m).display,files:m.files || [],raw_note:m.raw_note,
                raw_original:m.raw_original,raw_pictures:m.raw_pictures,media_aliases:m.media_aliases};
    if(rawOverride != null) card.raw = rawOverride;
    var time = part.at || m.at || (Number(m.ts) > 0 ? fmtTime(m.ts).slice(6, 11) : "");
    var note = "子代理回传 · " + esc(part.status) + (time ? " · " + esc(time) : "");
    if(mode === "mixed") note += " · 原文";
    var header = grpHeadHtml("system", part.title, "", false, note);
    var content = msgCards(card, idx, mode, "", true) + (mode === "mixed" ? mediaLinks(card) : mediaHtml(card, mode));
    if(mode !== "raw" && estLines(body) > FOLD_LINES){
      return contextFoldHtml("return:" + contextIdentity(part.raw || body),
        header.replace(/^<div /, "<span ").replace(/<\/div>$/, "</span>"), content, "system subagent-return-card");
    }
    return "<div class='mgrp system subagent-return-card'>" + header + content + "</div>";
  }

  function systemCardHtml(text, mode){
    var m = {role: "system", text: text, raw: text, chars: text.length};
    return "<div class='mgrp system'>" + grpHeadHtml("system", "system", "", false, mode === "mixed" ? mixNoteOf(m) : text.length + " 字") +
      mcHtml(m, "", mode, "", null, "", true) + "</div>";
  }

  function markBadge(mk){
    if(!mk) return "";
    var label = MARK_LABEL[mk] || mk;
    var cls = MARK_CLASS[mk] || "";
    return "<span class='chb tag mk " + cls + "'>" + esc(label) + "</span>";
  }

  // tail：卡尾追加的小标签（v3.89 用户 m05321：裁切快照里那些「待发」）
  // 用户 m09986 第 3 条：别的插件塞进本轮消息里的段（alife_memory / alife_recall 这类）
  // 不是聊天消息。以前冷启动那一轮没有窗口快照，只能拿 user_prompt 整段按时间戳切，
  // 注入段就被切成一条「1249 字」的假 user 消息，点开原文是一大坨 JSON。
  // 这里给它单独一张卡：标题写段名，正文把外面那层 {"m": "…"} 剥掉再按行铺。
  // 用户 m12096 第 4 条：通用渲染兜底，个别插件再单独照顾。
  // 用户本轮第 ① 条：宿主挪到末尾的动态段（dynamic_tail）也是 markdown，走 md 行渲染。
  var SEG_STYLE = { alife_memory: "json", alife_recall: "text", alife_rules: "md", dynamic_tail: "md" };

  // 用户本轮第 ③ 条：注入卡的「联动美化 / 通用美化」档位记在 localStorage 里。
  // 默认联动档（Alife 记忆段专属排版），点标签退回通用档，方便对比别的插件注入长什么样。
  var SEG_STYLE_KEY = "mdp_seg_style";
  function segStylePref(){
    try{ return localStorage.getItem(SEG_STYLE_KEY) === "generic" ? "generic" : "alife"; }
    catch(e){ return "alife"; }
  }
  function setSegStyle(v){
    var val = (String(v) === "generic") ? "generic" : "alife";
    try{ localStorage.setItem(SEG_STYLE_KEY, val); }catch(e){}
    return val;
  }
  // 段名右边那个可点标签：写的是当前档位，点一下换到另一档（app.js 的 segStyleClick 接）。
  function segStylePill(){
    return segStylePref() === "alife"
      ? "<span class='chb segpill' data-segstyle='alife'>联动美化</span>"
      : "<span class='chb segpill off' data-segstyle='generic'>通用美化</span>";
  }

  // 行内标记：**粗体** 与 `代码`。先转义再替换，用户文本里的尖括号不会被当成标签。
  function segInline(s){
    return esc(String(s == null ? "" : s))
      .replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>")
      .replace(/`([^`\n]+)`/g, "<code>$1</code>");
  }

  // JSON 叶子值按类型上色：字符串 / 数字 / 布尔 / 空。
  function segJsonVal(v){
    if(v === null || v === undefined) return "<span class='v z'>null</span>";
    var t = typeof v;
    if(t === "boolean") return "<span class='v b'>" + (v ? "true" : "false") + "</span>";
    if(t === "number") return "<span class='v n'>" + esc(String(v)) + "</span>";
    if(t === "string") return "<span class='v s'>" + esc(v) + "</span>";
    return "<span class='v z'>" + esc(String(v)) + "</span>";
  }

  // JSON 树：每层缩进，key 弱色，值按类型上色，数组下标写成 [0]。
  // 用户本轮第 ① 条：对象/数组折成 details，前两层默认展开、第三层起收起，
  // 大段 JSON 不再一屏铺到底。缩进挂在 summary 和行上，details 自己不带 padding。
  function segJsonTree(v, depth){
    var pad = "padding-left:" + (depth * 14) + "px";
    if(v === null || v === undefined) return "<div class='segjrow' style='" + pad + "'><span class='k'>null</span></div>";
    if(typeof v !== "object") return "<div class='segjrow' style='" + pad + "'>" + segJsonVal(v) + "</div>";
    var arr = Array.isArray(v), keys = arr ? v.map(function(_, i){ return i; }) : Object.keys(v);
    if(!keys.length) return "<div class='segjrow' style='" + pad + "'><span class='k'>" + (arr ? "[]" : "{}") + "</span></div>";
    return keys.map(function(k){
      var val = v[k], label = arr ? "[" + k + "]" : String(k);
      if(val && typeof val === "object"){
        var sub = Array.isArray(val) ? (val.length + " 项") : (Object.keys(val).length + " 键");
        return "<details class='segjnode'" + (depth < 2 ? " open" : "") + ">" +
               "<summary class='segjsum' style='" + pad + "'><span class='k'>" + esc(label) + "</span>" +
               "<span class='segjmeta'>" + sub + "</span></summary>" +
               segJsonTree(val, depth + 1) + "</details>";
      }
      return "<div class='segjrow' style='" + pad + "'><span class='k'>" + esc(label) + "</span>" +
             segJsonVal(val) + "</div>";
    }).join("");
  }

  // 用户本轮第 ③ 条：Alife 记忆段的真实排版。
  // 真实快照（D:/KiraAI/data/plugin_data/kira-ai-plugin-multi-decision/requests/dm_admin/*.json）
  // 里 alife_memory 的正文是 {"m": "【记忆·全局】会话｜名单\n<uid> <类型> <正文> ★N <日期>\n
  // 会话=…\n1|AL1|日期|-|摘要\n- 时间 角色｜内容\n（另有 N 条未展示…）"}。
  // 认不出结构（事实 + 记忆少于 2 条）就返回空串，调用方退回通用美化。
  var SEG_ALIFE_KIND = {
    ev: "事件", pf: "偏好", pr: "关系", rs: "资源", re: "关系",
    fa: "事实", co: "结论", sf: "自我", cm: "常识"
  };
  // 用户 m04290 图3：事实行的类型码不止上面这 9 个（真实记忆里出现了 cm=常识），
  // 以前认不出的整行被甩到卡片最底下原样铺出来，看着像没美化的漏网条目。
  // 现在按「uid + 2~3 个字母的类型码 + 正文」认行，没登记的码就把码本身当类型标签显示。
  // 用户 m15963 第 3 条：专属美化还不够。首行 `【记忆·全局】会话｜k=名|名、k=名…` 以前原样铺
  // 四行，事实行的 uid 也不翻名字，fa/co 两种类型认不出来被甩到卡片最底下。这里把名单折成
  // 可展开的表格，并用它把 uid 翻成显示名。
  function segAlifeAlias(line){
    var m = String(line || "").match(/^【([^】]*)】\s*([^｜|]*)[｜|]\s*([\s\S]*)$/);
    if(!m) return null;
    var map = {}, list = [];
    String(m[3]).split("、").forEach(function(seg){
      var s = seg.trim();
      if(!s) return;
      var eq = s.indexOf("=");
      if(eq <= 0) return;
      var key = s.slice(0, eq).trim();
      var disp = s.slice(eq + 1).trim();
      var bar = disp.indexOf("|");
      if(bar >= 0) disp = disp.slice(0, bar).trim();
      if(!key) return;
      map[key] = disp || key;
      list.push({key: key, name: disp || key});
    });
    return {scope: String(m[1]).trim(), session: String(m[2]).trim(), map: map, list: list};
  }
  function segAlifeName(map, key){
    if(!key) return "";
    var n = map[key];
    if(!n) return key;
    // 名单里存的是「机器人名:dm:123456」这种会话串，显示时压成「dm 123456」。
    var sm = n.match(/^[^:]+:(dm|gm):(\d+)$/);
    if(sm) return sm[1] + " " + sm[2];
    return n;
  }
  // 用户 m42463 图2：会话标签只留名字，gm/gp/dm 后面的群号或 QQ 号不画。
  function segAlifeSessLabel(s){
    var t = String(s == null ? "" : s).trim();
    t = t.replace(/(?:[:：]\s*)?(?:gm|gp|dm):[^\s】\]]+/gi, "");
    return t.trim();
  }
  // 最近记录里的 assistant 正文是整串 JSON，抽成「正文 + 工具名」再画，别把 JSON 糊在卡上。
  // 用户 m20864 第 7 条：最近记录里塞着宿主原始封装（[message_id: uuid]、
  // [user_nickname: 我, user_id: admin]、[@你]），对看记录的人是噪音；
  // 抽成「正文 + 昵称 + 是否 @」三样，封装不画。
  function segAlifeMsgMeta(s){
    var t = String(s == null ? "" : s);
    var nm = "", at = false;
    var mt = t.match(/^\[(\d{1,2}:\d{2})\]\s*/);
    if(mt) t = t.slice(mt[0].length);
    t = t.replace(/\[message_id:[^\]]*\]\s*/g, "");
    // 用户 m30814 第 3 条：上游存的群聊原始包带 group_nickname，旧写法只认紧跟着 user_id 的那种，
    // 群名片那一截会留在正文里；这里把 user_nickname 之后到 ] 的其它字段一并当元信息去掉。
    var um = t.match(/\[user_nickname:\s*([^,\]]+)[^\]]*\]\s*/);
    if(um){ nm = String(um[1]).trim(); t = t.replace(um[0], ""); }
    if(/\[@[^\]]*\]/.test(t)){ at = true; t = t.replace(/\[@[^\]]*\]\s*/g, ""); }
    t = t.replace(/^[｜|]\s*/, "").replace(/\s+/g, " ").trim();
    return {text: t, name: nm, at: at};
  }
  // 用户 m30814 第 3 条：上游记忆插件会把原始消息包（{"role":"user","content":…}）
  // 整串当摘要存下来，记录页直接渲染就成了「没脱壳」的 JSON。这里只在展示层解包，
  // 不动存储：认 role=user/assistant 的消息包，content 是字符串直接取，是数组只拼
  // type=text 的 text；解出来还是消息包就再解一层；解析失败、非消息包都原样返回。
  function segAlifePkg(v){
    var n = 0;
    while(n < 3){
      if(v && typeof v === "object" && !Array.isArray(v)) return v;
      if(typeof v !== "string") return null;
      var s = v.trim();
      if(s.charAt(0) !== "{") return null;
      try{ v = JSON.parse(s); }catch(e){ return null; }
      n++;
    }
    return null;
  }
  function segAlifeIsMsg(o){
    return !!o && (o.role === "user" || o.role === "assistant");
  }
  function segAlifeContent(c){
    if(typeof c === "string") return c;
    if(!Array.isArray(c)) return null;
    var out = [];
    c.forEach(function(p){
      if(p && typeof p === "object" && p.type === "text" && typeof p.text === "string") out.push(p.text);
    });
    if(!out.length) return null;
    return out.join("\n");
  }
  function segAlifeUnpack(v){
    var pkg = segAlifePkg(v), tools = [], txt = null, n = 0;
    while(segAlifeIsMsg(pkg) && n < 4){
      var body = segAlifeContent(pkg.content);
      if(body == null) return null;
      (Array.isArray(pkg.tool_calls) ? pkg.tool_calls : []).forEach(function(c){
        var name = c && c.function && c.function.name;
        if(name) tools.push(String(name));
      });
      txt = body;
      pkg = segAlifePkg(body);
      n++;
    }
    return txt == null ? null : {text: txt, tools: tools};
  }
  function segAlifeBody(s){
    var raw = String(s == null ? "" : s);
    var u = segAlifeUnpack(s);
    // 普通文本解不出消息包就原样还回去，不额外压缩空白、不动封装。
    if(!u || (!u.text && !u.tools.length)) return raw;
    return segAlifeMsgMeta(u.text).text;
  }
  function segAlifeRecent(body){
    var s = String(body == null ? "" : body).trim();
    // 用户 m30814 第 3 条：最近记录里也可能是上游原始消息包，先整包解一层再走原有处理。
    var pkg = segAlifeUnpack(s);
    if(pkg){
      var pmeta = segAlifeMsgMeta(String(pkg.text).replace(/<\/?text>/g, ""));
      if(pmeta.text || pkg.tools.length) return {text: pmeta.text, tools: pkg.tools, name: pmeta.name, at: pmeta.at};
    }
    if(s.charAt(0) !== "{") return {text: s, tools: []};
    var v = null;
    try{ v = JSON.parse(s); }catch(e){ v = null; }
    if(!v){
      // 长正文会被上游截断成「…」，整串解析不了，退回正则抽 content 与工具名。
      var cm = s.match(/"content"\s*:\s*"((?:[^"\\]|\\.)*)/);
      var t2 = cm ? cm[1] : "";
      // 用户 m30814 第 3 条：content 是数组时上面抽不到；被上游截断的数组整串又解析不了，
      // 这里只认 type=text 的 part，拼起来当正文，拼不出内容就仍然原样显示。
      if(!cm && /"content"\s*:\s*\[/.test(s)){
        var parts = [], re2 = /"type"\s*:\s*"text"\s*,\s*"text"\s*:\s*"((?:[^"\\]|\\.)*)"/g, mm2;
        while((mm2 = re2.exec(s))) parts.push(mm2[1]);
        if(parts.length) t2 = parts.join(" ");
      }
      t2 = t2.replace(/\\n/g, " ").replace(/\\"/g, "\"").replace(/<\/?text>/g, "").replace(/\s+/g, " ").trim();
      var tl = [], re = /"name"\s*:\s*"([^"]+)"/g, mm;
      while((mm = re.exec(s))) tl.push(mm[1]);
      if(!t2 && !tl.length) return {text: s, tools: []};
      var meta2 = segAlifeMsgMeta(t2);
      return {text: meta2.text, tools: tl, name: meta2.name, at: meta2.at};
    }
    var txt = typeof v.content === "string" ? v.content : "";
    txt = txt.replace(/<\/?text>/g, "").replace(/\s+/g, " ").trim();
    var tools = [];
    (Array.isArray(v.tool_calls) ? v.tool_calls : []).forEach(function(c){
      var n = c && c.function && c.function.name;
      if(n) tools.push(String(n));
    });
    if(!txt && !tools.length) return {text: s, tools: []};
    var meta3 = segAlifeMsgMeta(txt);
    return {text: meta3.text, tools: tools, name: meta3.name, at: meta3.at};
  }
  function segAlifeTools(list){
    if(!list || !list.length) return "";
    return list.map(function(n){ return "<span class='segalife-tool'>" + esc(n) + "</span>"; }).join("");
  }
  function segAlifeHtml(raw){
    var text = String(raw == null ? "" : raw);
    var t = text.trim();
    if(t.charAt(0) === "{"){
      try{
        var v = JSON.parse(t);
        if(v && typeof v === "object" && !Array.isArray(v)){
          var ks = Object.keys(v);
          if(ks.length === 1 && typeof v[ks[0]] === "string") text = v[ks[0]];
        }
      }catch(e){}
    }
    var mems = [], facts = [], scopes = [], recents = [], notes = [], rest = [];
    var alias = null;
    // 用户 m18331 图1：`会话=xxx` 以前原样铺一行灰底，看着像调试输出；这里拆成字段，
    // 跟名单里的会话串去重后只留一份。
    var scopeSession = "";
    String(text).split(/\r?\n/).forEach(function(ln){
      var s = ln.replace(/\s+$/, "");
      if(!s.trim()) return;
      // 记忆行：序号|标签|日期|占位|摘要
      var mm = s.match(/^(\d{1,3})\|([^|]*)\|([^|]*)\|([^|]*)\|(.+)$/);
      if(mm){ mems.push({tag: mm[2].trim(), ts: mm[3].trim(), body: mm[5].trim()}); return; }
      // 事实行：<uid> <类型> <正文> [★N] [>关系链] <日期>
      var fm = s.match(/^([A-Za-z0-9_\-]{2,})\s+([a-z]{2,3})\s+(.+)$/);
      if(fm){
        var body = fm[3], star = "", ts = "", chain = "";
        var dm = body.match(/\s(\d{2}-\d{2}(?:~\d{2}-\d{2})?)\s*$/);
        if(dm){ ts = dm[1]; body = body.slice(0, dm.index); }
        var cm = body.match(/\s*(>[^\s>]+(?:>[^\s>]+)*)\s*$/);
        if(cm){ chain = cm[1]; body = body.slice(0, cm.index); }
        var sm = body.match(/\s*★(\d+)\s*$/);
        if(sm){ star = sm[1]; body = body.slice(0, sm.index); }
        facts.push({uid: fm[1], kind: fm[2], body: body.replace(/\s+$/, ""), star: star, ts: ts, chain: chain});
        return;
      }
      // 首行名单：【记忆·全局】会话｜k=名、k=名…
      if(/^【/.test(s)){
        var al = segAlifeAlias(s);
        if(al && al.list.length){ if(!alias) alias = al; else scopes.push(s); return; }
        scopes.push(s); return;
      }
      var sm2 = s.match(/^会话\s*=\s*(.+)$/);
      if(sm2){ if(!scopeSession) scopeSession = sm2[1].trim(); return; }
      // 最近记录：- MM-DD HH:MM U|A <uid>｜内容　来自 <别名>
      if(/^[-*]\s+/.test(s)){
        var r = s.replace(/^[-*]\s+/, "");
        var rm = r.match(/^(\d{2}-\d{2})\s+(\d{2}:\d{2})\s+([UA])\s*(.*?)\s*[｜|]\s*([\s\S]*)$/);
        if(rm){
          var content = rm[5], from = "";
          var f2 = content.match(/^([\s\S]*?)\s*来自\s*(.+?)\s*$/);
          if(f2){ content = f2[1]; from = f2[2]; }
          recents.push({date: rm[1], time: rm[2], role: rm[3], uid: rm[4],
                        body: content.trim(), from: from});
          return;
        }
        recents.push({body: r});
        return;
      }
      if(/^（另有/.test(s) || /^\(另有/.test(s)){ notes.push(s); return; }
      rest.push(s);
    });
    if(mems.length + facts.length < 2) return "";
    var amap = alias ? alias.map : {};
    var scopeName = segAlifeSessLabel((alias && alias.scope) ? alias.scope : "");
    var sess = segAlifeSessLabel((alias && alias.session) ? alias.session : scopeSession);
    var aliasCount = (alias && alias.list && alias.list.length) ? alias.list.length : 0;
    var h = "<div class='segbox segalife'>";
    // 用户 m19461 图2：顶上原来是「作用域 + 三项计数 + 一大段空白 + 会话串」挤在一行，
    // 屏幕一宽会话串就甩到最右边、层级也糊。现在全部靠左，不再拉满整行。
    // 用户 m29202：统计跟着「记忆·全局」排在同一行；卡头已经写了字数，这里不再重复。
    h += "<div class='segalife-top'>" +
         "<div class='segalife-head'>" +
         (scopeName ? "<span class='segalife-scopebadge'>" + esc(scopeName) + "</span>" : "") +
         "<div class='segalife-metrics'>" +
         "<span class='segalife-metric'><b>" + mems.length + "</b> 条记忆</span>" +
         "<span class='segalife-metric'><b>" + facts.length + "</b> 条事实</span>" +
         (aliasCount ? "<span class='segalife-metric'><b>" + aliasCount + "</b> 个名单</span>" : "") +
         "</div>" +
        (sess ? "<span class='segalife-sess'>" + esc(sess) + "</span>" : "") +
         "</div>" +
         "</div>";
    if(aliasCount){
      h += "<div class='segalife-alias'><div class='segalife-aliasgrid'>" +
           alias.list.map(function(a){
             return "<span class='segalife-aliasrow'><span class='segalife-aliasid'>" +
                    esc(a.key) + "</span><span class='segalife-aliasnm'>" + esc(segAlifeName(amap, a.key)) + "</span></span>";
           }).join("") +
           "</div></div>";
    }
    // 会话= 跟名单里的会话串一样就是重复，只在不一样时单独画一行。
    var scopeSessLabel = segAlifeSessLabel(scopeSession);
    if(scopeSessLabel && scopeSessLabel !== sess){
      h += "<div class='segalife-scope'>会话 · " + esc(scopeSessLabel) + "</div>";
    }
    // 用户 m05079 图3：原文里那些「【常识｜世界】」「【事实】」小节行，是给模型看的分组，
    // 美化后每个条目自己带类型徽标、顶栏也有计数，再铺一行灰底像调试输出，直接丢掉。
    scopes.forEach(function(s){
      // 只丢「光秃秃的分组行」：剥掉【…】和 ※ · | 这类符号后什么都不剩，就是
      // 「【常识｜世界】※」「【事实】」这种给模型看的分组标题，条目自己有类型徽标。
      // 带内容的【记忆·全局】会话｜名单 这类仍照原样留着。
      var _rest = String(s).replace(/^【[^】]*】/, "").replace(/[※·・\-–—\s|｜]/g, "");
      if(!_rest) return;
      h += "<div class='segalife-scope'>" + esc(s) + "</div>";
    });
    if(mems.length){
      // 用户 m05079 图3：顶栏已经写了「N 条记忆 / N 条事实」，这里不再重复一个「记忆 N」小节标题。
      h += "<div class='segalife-list'>";
      mems.forEach(function(it){
        h += "<div class='segalife-item'>" +
             "<span class='segalife-lead'><span class='segalife-tag'>" + esc(it.tag || "记忆") + "</span></span>" +
             "<span class='segalife-body'>" + segInline(segAlifeBody(it.body)) + "</span>" +
             (it.ts ? "<span class='segalife-ts'>" + esc(it.ts) + "</span>" : "") +
             "</div>";
      });
      h += "</div>";
    }
    if(facts.length){
      // 用户 m05079 图3：同记忆，事实也不再加小节标题。
      h += "<div class='segalife-list'>";
      facts.forEach(function(it){
        h += "<div class='segalife-item fact'>" +
             "<span class='segalife-lead'>" +
             "<span class='segalife-tag'>" + esc(segAlifeName(amap, it.uid)) + "</span>" +
             "<span class='segalife-kind k-" + esc(it.kind) + "'>" + esc(SEG_ALIFE_KIND[it.kind] || it.kind) + "</span>" +
             "</span>" +
             "<span class='segalife-body'>" + segInline(it.body) + "</span>" +
             (it.chain ? "<span class='segalife-chain'>" + esc(it.chain) + "</span>" : "") +
             (it.ts ? "<span class='segalife-ts'>" + esc(it.ts) + "</span>" : "") +
             (it.star ? "<span class='segalife-star'>★" + esc(it.star) + "</span>" : "") +
             "</div>";
      });
      h += "</div>";
    }
    if(recents.length){
      var recRows = [], recIndex = {};
      recents.forEach(function(it){
        var rb = segAlifeRecent(it.body);
        var dk = [it.date, it.time, it.role, it.from, rb.text, (rb.tools || []).join(",")].join("|");
        var row = recIndex[dk];
        if(row){ row.n++; return; }
        row = {it: it, rb: rb, n: 1};
        recIndex[dk] = row;
        recRows.push(row);
      });
      h += "<div class='segalife-sec'>最近<span class='k'>" + recents.length + "</span></div>";
      recRows.forEach(function(row){
        var it = row.it, rb = row.rb;
        var body = segInline(rb.text) + segAlifeTools(rb.tools) +
                   (rb.at ? "<span class='segalife-rat'>@你</span>" : "");
        var dup = row.n > 1 ? "<span class='segalife-rdup'>×" + row.n + "</span>" : "";
        if(!it.date){
          h += "<div class='segalife-recent'><div class='segalife-rbody'>" + body + dup + "</div></div>";
          return;
        }
        var nm = rb.name || (it.from ? segAlifeName(amap, it.from) : "");
        h += "<div class='segalife-recent'>" +
             "<div class='segalife-rhead'>" +
             "<span class='segalife-rt'>" + esc(it.date + " " + it.time) + "</span>" +
             "<span class='segalife-rrole " + (it.role === "A" ? "a" : "u") + "'>" + esc(it.role) + "</span>" +
             (nm ? "<span class='segalife-rname'>" + esc(nm) + "</span>" : "") +
             dup +
             "</div>" +
             "<div class='segalife-rbody'>" + body + "</div>" +
             "</div>";
      });
    }
    notes.forEach(function(s){
      // 用户 m18331 图1：结尾原来是斜体灰字「（另有 1 条未展示 · 用 next_batch 继续找）」，
      // 后半句是给模型看的指令，对看记录的人没意义；改成一条带分隔线的尾注。
      var nm = String(s).match(/^[（(]\s*另有\s*(\d+)\s*条未展示/);
      if(nm){
        // 用户 m19461 图2：尾部从「一条通栏虚线」改成居左的小胶囊，跟上面的条目分开
        h += "<div class='segalife-foot'>" +
             "<span class='segalife-footmark'>\u22ef</span>" +
             "<span class='segalife-foottxt'>还有 <b>" + esc(nm[1]) + "</b> 条未展示</span></div>";
        return;
      }
      h += "<div class='segalife-note'>" + esc(s) + "</div>";
    });
    rest.forEach(function(s){ h += "<div class='segalife-raw'>" + segInline(s) + "</div>"; });
    return h + "</div>";
  }

  function segPrettyHtml(raw, seg){
    var text = String(raw == null ? "" : raw);
    var t = text.trim();
    var style = SEG_STYLE[String(seg || "")] || "";
    // 常见壳子：{"m": "…"} / {"memory": "…"}——只有一个字符串值时剥掉
    if(t.charAt(0) === "{"){
      try{
        var v = JSON.parse(t);
        if(v && typeof v === "object" && !Array.isArray(v)){
          var keys = Object.keys(v);
          if(keys.length === 1 && typeof v[keys[0]] === "string"){ text = v[keys[0]]; t = text.trim(); }
        }
      }catch(e){}
    }
    // 剥完还是整段 JSON 对象/数组：渲染成缩进的键值树，别糊成一坨长行。
    // text 档强制按行、md 档走 markdown 行渲染；json 档强制树，解析失败退回按行。
    if(style !== "text" && style !== "md" && t && (t.charAt(0) === "{" || t.charAt(0) === "[")){
      try{
        var obj = JSON.parse(t);
        if(obj && typeof obj === "object"){
          return "<div class='segbox'><div class='segjson'>" + segJsonTree(obj, 0) + "</div></div>";
        }
      }catch(e){}
    }
    var out = [], pendingGap = false;
    String(text).split(/\r?\n/).forEach(function(ln){
      var s = ln.replace(/\s+$/, "");
      // 用户本轮第 ① 条：连续空行只留一个，开头和结尾的空行直接丢掉。
      if(!s.trim()){ pendingGap = true; return; }
      if(pendingGap && out.length) out.push("<div class='segln gap'></div>");
      pendingGap = false;
      // 用户 m28375：通用美化不再折叠长文本，按普通段落正常排列。
      var hm = s.match(/^\s{0,3}#{1,6}\s+(.+)$/);
      if(hm){ out.push("<div class='segh'>" + segInline(hm[1].trim()) + "</div>"); return; }
      // 用户 m20864 第 8 条：缩进过的标签行（<msg …>）以前靠 pre-wrap 留前导空格，
      // 比别的行多缩一截，看着像没对齐；这里单独画成代码块。
      var cdm = s.match(/^(?: {2,}|\t+)([<{\[].*)$/);
      if(cdm){ out.push("<div class='segcode'>" + esc(cdm[1]) + "</div>"); return; }
      // 用户 m30814 第 4 条：有序列表去掉编号徽章，只按项目符号排。
      // 用户 m04290 图4 要求通用美化别猜结构，所以这里只剥掉「1. 2.」的序号，
      // 不画数字也不改行序；认不出的一律原样铺（下面没有别的结构猜测）。
      var om = s.match(/^\s*\d{1,3}[.)]\s+(.+)$/);
      if(om){ out.push("<div class='segli'>" + segInline(om[1]) + "</div>"); return; }
      var bm = s.match(/^\s*[-*]\s+(.+)$/);
      if(bm){ out.push("<div class='segli'>" + segInline(bm[1]) + "</div>"); return; }
      // 用户本轮第 ① 条：> 引用单独一块，左边一条竖线。
      var qm = s.match(/^\s*>\s?(.*)$/);
      if(qm){ out.push("<div class='segquote'>" + segInline(qm[1]) + "</div>"); return; }
      // 用户 m19461 图3：通用美化再往前走一步——插件常用「【小节】」「k=v」「a|b|c」这几种写法，
      // 以前一律按纯文本铺开，看着像调试输出。
      var sm3 = s.match(/^\s*【([^】]{1,24})】\s*(.*)$/);
      if(sm3){
        out.push("<div class='segh'>" + segInline(sm3[1].trim()) + "</div>");
        if(sm3[2].trim()) out.push("<div class='segln'>" + segInline(sm3[2].trim()) + "</div>");
        return;
      }
      var em = s.match(/^\s*([^\s=＝{}\[\]"',]{1,24})\s*[=＝]\s*(.+)$/);
      if(em){
        out.push("<div class='segkv'><span class='k'>" + esc(em[1]) + "</span>" +
                 "<span class='v'>" + segInline(em[2]) + "</span></div>");
        return;
      }
      // 用户 m04290 图4：不再猜「a|b|c」是表格——分隔符在别的插件里可能是路径、参数、
      // 或者正文的一部分，硬拆成表格会把内容读错。认不出的格式一律保持原文。
      var fm2 = s.match(/^[（(]\s*另有\s*(\d+)\s*条/);
      if(fm2){
        out.push("<div class='segfoot'><span class='segfootmark'>\u22ef</span>还有 <b>" +
                 esc(fm2[1]) + "</b> 条未展示</div>");
        return;
      }
      // key: value —— key 不含空格、不超过 24 字；「https://…」这种地址不算键值，
      // 「{"a":1}」这种 JSON 片段也不算（key 里带括号引号逗号的一律跳过）
      var km = s.match(/^\s*([^\s:：{}\[\]"',]{1,24})\s*[:：]\s*(.+)$/);
      if(km && !/^[a-z][a-z0-9+.-]*:\/\//i.test(s)){
        out.push("<div class='segkv'><span class='k'>" + esc(km[1]) + "</span>" +
                 "<span class='v'>" + segInline(km[2]) + "</span></div>");
        return;
      }
      out.push("<div class='segln'>" + segInline(s) + "</div>");
    });
    return "<div class='segbox'>" + out.join("") + "</div>";
  }

  // 用户 m12780 第 ② 条：宿主挪到本轮末尾的动态段以前借 systemCardHtml 画，
  // 组头写着「system」，看着像一条系统消息。它其实是注入段，走注入卡、组头写 seg。
  // 用户 m15963 第 4 条：动态段是几段拼起来的（Format + Time），以前整串塞进一张卡，
  // 现在按「## 标题」切开，一段一张卡，序号接着往下排。
  function relocParts(text, names){
    var raw = String(text == null ? "" : text);
    var list = (names || []).filter(function(x){ return !!x; });
    var parts = [], cur = null;
    raw.split(/\r?\n/).forEach(function(ln){
      var hm = ln.match(/^\s{0,3}##\s+(.+?)\s*$/);
      if(hm){
        if(cur) parts.push(cur);
        cur = {head: hm[1], lines: []};
        return;
      }
      if(!cur) cur = {head: "", lines: []};
      cur.lines.push(ln);
    });
    if(cur) parts.push(cur);
    if(!parts.length || (parts.length === 1 && !parts[0].head)){
      return [{head: "", text: raw, name: list.length ? list.join(" · ") : "dynamic_tail"}];
    }
    return parts.map(function(p, i){
      var body = p.lines.join("\n").replace(/^\s*\n+/, "").replace(/\s+$/, "");
      var nm = (list.length === parts.length) ? list[i] : (p.head || ("part" + (i + 1)));
      return {head: p.head, text: body, name: nm};
    }).filter(function(p){ return !!p.text || !!p.head; });
  }
  function dynamicSegment(m){
    return m.seg === "dynamic_tail" || m.kind === "dynamic" || m.kind === "handoff" || m.seg === "pm-subagent-return-note";
  }
  function segmentSource(m){
    if(m.kind === "handoff" && (!m.source || m.source === "plugin")) return "交接提醒";
    if(m.source && !["plugin","system","framework"].includes(m.source)) return m.source;
    return String(m.head || "").replace(/^\s*##[ \t]+/, "").trim() ||
      (m.segname && m.segname !== "dynamic_tail" ? m.segname : "") || (dynamicSegment(m) ? "宿主" : m.seg);
  }
  function segmentGroups(cards){
    var groups = [];
    for(var i = 0; i < cards.length;){
      var first = cards[i++], rows = [first], id = first.observationId;
      while(i < cards.length && (id ? cards[i].observationId === id :
        !cards[i].observationId && dynamicSegment(first) && dynamicSegment(cards[i]))) rows.push(cards[i++]);
      var sources = new Set(rows.map(segmentSource).filter(Boolean));
      var label = rows.some(dynamicSegment) ? "动态段" : "插件注入";
      var position = "";
      if(id && Number.isInteger(first.at) && typeof first.after === "boolean"){
        position = first.after ? (first.at ? "第 " + first.at + " 条后" : "开头") : "第 " + (first.at+1) + " 条前";
      }
      groups.push({id:id, rows:rows, sources:Array.from(sources).join(" · "), label:label, position:position});
    }
    return groups;
  }
  // A captured group is one disclosure. Detail section IV already supplies its own.
  function contextSegments(cards, mode, start, insideSection){
    var ordinal = start == null || start === "" ? null : Number(start);
    return segmentGroups(cards).map(function(group){
      var body = group.rows.map(function(card){
        return segCardHtml(Object.assign({}, card, {inContext:true}), ordinal == null ? "" : ordinal++, mode, "", true);
      }).join("");
      if(!group.id && !dynamicSegment(group.rows[0])) return "<div class='mgrp seg'>" + body + "</div>";
      // 用户本轮（图4/图8）：注入组头不再重复列段名，只写总段数与总字数。
      var totalChars = group.rows.reduce(function(sum, r){
        var txt = r.raw_original != null ? r.raw_original : (r.content != null ? r.content : (r.raw != null ? r.raw : r.text));
        return sum + rawParts(txt).length;
      }, 0);
      var summary = "<span class='rq seg'>动态注入</span><span class='context-count'>" +
        group.rows.length + " 段 · " + totalChars + " 字" +
        (insideSection && group.position ? " · " + group.position : group.id ? " · 仅本轮" : "") + "</span>";
      // 用户图2：段落内部已经有了本段的头，这里再补一条重复的小条只是噪声。
      if(insideSection) return "<div class='mgrp seg'>" + body + "</div>";
      return contextFoldHtml("segments:" + (group.id || contextIdentity(body)), summary, body, "seg");
    }).join("");
  }
  function contextSegmentCard(m, pictures, aliases){
    var seg = m.seg || m.name || "未命名";
    var handoff = m.kind === "handoff" || seg === "pm-subagent-return-note";
    var original = m.raw_original != null ? m.raw_original : (m.content != null ? m.content : (m.raw != null ? m.raw : m.text));
    var raw = rawParts(original);
    return Object.assign({}, m, {role:"user", seg:handoff || m.kind === "dynamic" ? "dynamic_tail" : seg,
      kind:handoff ? "handoff" : m.kind, segname:m.segname || (handoff ? "交接提醒" : seg),
      raw:raw, raw_original:original, text:raw, chars:raw.length, raw_pictures:pictures,
      media_aliases:m.media_aliases || aliases});
  }
  function observationHtml(observation, mode, pictures, aliases){
    var parts = observation.parts.filter(Boolean);
    var rows = parts.every(function(p){ return typeof p.text === "string"; })
      ? detailSegmentRows(parts, observation) : parts;
    var cards = rows.map(function(part){
      return contextSegmentCard(Object.assign({}, part, {observationId:observation.id, phase:observation.phase}), pictures, aliases);
    });
    return contextSegments(cards, mode);
  }
  // 用户本轮（图8）：同一个槽位里紧挨着的多条注入观测合并成一条「动态注入」折叠行，
  // 折叠态只显示总段数与总字数，展开后仍按每张卡各自美化显示。
  function observationGroupsHtml(groups, mode, pictures, aliases){
    var list = Array.isArray(groups) ? groups : [];
    var html = "", i = 0;
    function isInjObs(obs){
      if(!obs || !Array.isArray(obs.parts)) return false;
      var parts = obs.parts.filter(Boolean);
      return parts.length > 0 && parts.every(function(p){ return typeof p.text === "string"; });
    }
    while(i < list.length){
      if(!isInjObs(list[i])){
        html += observationHtml(list[i], mode, pictures, aliases);
        i++;
        continue;
      }
      var run = [list[i++]];
      while(i < list.length && isInjObs(list[i])) run.push(list[i++]);
      if(run.length === 1){
        html += observationHtml(run[0], mode, pictures, aliases);
        continue;
      }
      var mergedId = "merged:" + run.map(function(o){ return String(o.id || ""); }).join("|");
      var cards = [];
      run.forEach(function(obs){
        var parts = obs.parts.filter(Boolean);
        var rows = detailSegmentRows(parts, obs);
        rows.forEach(function(part){
          cards.push(contextSegmentCard(Object.assign({}, part, {observationId:mergedId, phase:obs.phase}), pictures, aliases));
        });
      });
      html += contextSegments(cards, mode);
    }
    return html;
  }

  function relocCardHtml(text, mode, names, idx, reminder){
    var parts = mode === "pretty" ? relocParts(text, names) : [{text:text, name:(names || []).join(" · ")}];
    return contextSegments(parts.map(function(p, i){
      return {seg:"dynamic_tail", segname:p.name, head:p.head, text:p.text, raw:p.text,
        relocatedReminder:i === 0 ? reminder : null};
    }), mode, idx);
  }

  // 用户 m18331 图1：卡头把「Alife_memory」和「alife_memory」并排写了两遍，看着像没做完。
  // 段名只是标题的蛇形/大小写变体时不再重复挂小 chip。
  // 用户 m20864 第 9 条：卡头已经写了段名，正文里再来一行同名的「## 段名」/「【段名】」
  // 就是重复标题；比对时把 # 和【】去掉再看。
  function segHeadKey(x){
    return String(x == null ? "" : x).replace(/^\s*#+\s*/, "").replace(/^【/, "").replace(/】\s*$/, "")
      .replace(/\s+/g, "").toLowerCase();
  }
  function segKeyRedundant(head, label){
    function norm(s){ return String(s == null ? "" : s).toLowerCase().replace(/[\s_\-.]+/g, ""); }
    var a = norm(head), b = norm(label);
    return !!a && !!b && a === b;
  }
  // 用户 task-10 第 6 条：同一条动态段在回复记录里跟着 system_relocated 走，按「## 标题」
  // 切成几张卡；决策记录里动态段是当注入段塞进 user_prompt_parts 的，injRows 给不出 head，
  // 于是只剩一张卡、卡头标题退化成段名「dynamic_tail」。这里用和 relocParts 一样的切法补
  // 一次，两边的卡头就都是「N · 动态段 格式强化（Format）」。
  // 老模板没有「## 标题」、只以「【格式强化】」起头时，把那一行提到卡头，正文里不再重复。
  function segDynParts(text){
    var raw = String(text == null ? "" : text);
    var parts = [], cur = null;
    raw.split(/\r?\n/).forEach(function(ln){
      var hm = ln.match(/^\s{0,3}##\s+(.+?)\s*$/);
      if(hm){
        if(cur) parts.push(cur);
        cur = {head: hm[1], lines: []};
        return;
      }
      if(!cur) cur = {head: "", lines: []};
      cur.lines.push(ln);
    });
    if(cur) parts.push(cur);
    if(!parts.length) return [];
    if(parts.length === 1 && !parts[0].head){
      var box = parts[0].lines.slice(), k = 0;
      while(k < box.length && !String(box[k]).trim()) k++;
      var bm = (k < box.length) ? String(box[k]).match(/^\s*【(.+?)】\s*$/) : null;
      if(!bm) return [];
      var rest = box.slice(k + 1).join("\n").replace(/^\s*\n+/, "").replace(/\s+$/, "");
      return rest ? [{head: bm[1], text: rest, name: bm[1]}] : [];
    }
    return parts.map(function(p, i){
      var body = p.lines.join("\n").replace(/^\s*\n+/, "").replace(/\s+$/, "");
      return {head: p.head, text: body, name: p.head || ("part" + (i + 1))};
    }).filter(function(p){ return !!p.text || !!p.head; });
  }
  function includesImage(original){
    return (Array.isArray(original) ? original : [original]).some(function(p){
      return p && /^(?:image|image_url|input_image|kira_image_ref)$/.test(p.type);
    });
  }
  function mediaLinks(m){
    if(!m.raw_pictures || includesImage(m.raw_original == null ? (m.content || m.raw) : m.raw_original)) return "";
    return contextMedia(m).map(function(p){
      return m.raw_pictures.link(typeof p === "string" ? {path:p} : p, m.media_aliases);
    }).join("");
  }
  function segmentRawHtml(m){
    var raw = m.raw_original != null ? m.raw_original : (m.raw == null ? m.text : m.raw);
    return (m.raw_pictures ? rawParts(raw, m.raw_pictures, m.media_aliases) : esc(rawParts(raw))) + mediaLinks(m);
  }

  function rawReturnBody(m, html, pictures){
    var links = mediaLinks(Object.assign({}, m, {raw_pictures:pictures}));
    return "<span class='return-original'>" + html + links + "</span>";
  }
  function detailRawMessage(m, number, pictures){
    if(!subagentNoticeOf(m) || tcRawLine(m)) return rawMessageHtml(m, number, pictures);
    var original = m.raw_original == null ? (m.content == null ? m.raw : m.content) : m.raw_original;
    if(original == null) original = m.text;
    var body = pictures ? rawParts(original, pictures, m.media_aliases) : esc(rawParts(original));
    return "[" + number + "] " + esc(rawRowLabel(m)) + "\n" + rawReturnBody(m, body, pictures) + "\n\n";
  }

  function comparisonSegment(m){
    var raw = rawExactOf(m);
    // 对照保留字段名和所有条目；仅把记忆序列化时转义的换行展开。
    if(m.seg !== "alife_memory") return raw;
    var prefix = raw.match(/^\s*##[^\n]*\n/), title = prefix ? prefix[0] : "";
    try {
      var obj = JSON.parse(raw.slice(title.length));
      if(!obj || Array.isArray(obj) || typeof obj !== "object") return raw;
      var keys = Object.keys(obj);
      if(!keys.length || !keys.every(function(k){return typeof obj[k] === "string";})) return raw;
      return title + keys.map(function(k){return k + ":\n" + obj[k];}).join("\n");
    } catch(e){ return raw; }
  }
  // 对照档注入段去掉首尾空行，避免卡片正文上下留出一大截空白；原文模式不动。
  function compareTrim(s){
    return String(s == null ? "" : s)
      .replace(/\r\n?/g, "\n")
      .replace(/^(?:[ \t]*\n)+/, "")
      .replace(/(?:\n[ \t]*)+$/, "");
  }
  function segCardHtml(m, idx, mode, ts, grp, tail){
    if(!m.inContext && dynamicSegment(m)) return contextSegments([m], mode, idx);
    var name = String(m.seg || "");
    var isDyn = dynamicSegment(m), media = contextMedia(m);
    var original = m.raw_original == null ? (m.raw == null ? m.text : m.raw) : m.raw_original;
    var raw = rawParts(original);
    var label = m.kind === "handoff" ? "交接提醒" : String(m.segname || name);
    if(label === "dynamic_tail") label = String(m.source || "宿主");
    // 用户 task-10 第 6 条：动态段还没拆过（没有卡头标题）时，先按「## 标题」拆成几张卡再画。
    // 子卡都带标题，不会再进来拆第二遍；外层已经有 mgrp seg 包着，这里只把卡并排放。
    if(name === "dynamic_tail" && !String(m.head || "").trim()){
      var dynParts = mode === "raw" || (mode === "mixed" && m.raw_original != null) || m.kind === "handoff" ? [] : segDynParts(raw);
      if(dynParts.length){
        var dynBase = (idx === "" || idx === null || idx === undefined) ? null : Number(idx);
        var dynHtml = "";
        dynParts.forEach(function(p, i){
          dynHtml += segCardHtml({seg: "dynamic_tail", segname: p.name, head: p.head, inContext:true,
                                  text: p.text, raw: p.text, chars: p.text.length,
                                  relocatedReminder: i === 0 ? m.relocatedReminder : null,
                                  mdp_reminders: remindersInPart(m.mdp_reminders, p.text, raw)},
                                 dynBase === null ? "" : (dynBase + i), mode, ts, grp, tail);
        });
        return dynHtml + mediaHtml({media:media}, mode);
      }
    }

    // 用户 m12096 图2：后端给注入段单独插的「## 段名」标题行已经并进正文开头，
    // 这里把它当卡头主标题、段名降级成旁边的小 chip，正文里那行不再重复画。
    var head = String(m.head || "").replace(/^[#\s]+/, "").replace(/\s+$/, "");
    var bodyRaw = raw;
    if(isDyn && mode === "pretty"){
      bodyRaw = bodyRaw.replace(/^\s*<system_reminder>\s*([\s\S]*?)\s*<\/system_reminder>\s*$/, "$1");
    }
    if(mode === "pretty" && m.kind === "handoff") bodyRaw = bodyRaw.replace(/^\s*交接提醒[：:]\s*/, "");
    // Older records can store a separate heading without a trailing line break.
    // 用户本轮（图4/图5/图7）：注入段正文常带前导空行（如 "\n## Alife_memory\n{...}"），
    // 先跳过前导空行再比对并剥掉标题行，否则会重复画出「| 标题」，且 Alife_memory 的
    // JSON 壳子开头不是 "{" 导致联动美化和通用美化全部失效。
    if(mode === "pretty" && m.head){
      var headTrim = String(m.head).replace(/^[ \t\r\n]+/, "").replace(/\s+$/, "");
      var probe = bodyRaw.replace(/^(?:[ \t]*\r?\n)+/, "");
      if(m.kind === "injection" && /^##[ \t]/.test(headTrim) && probe.startsWith(headTrim)){
        bodyRaw = probe.slice(headTrim.length).replace(/^[ \t]*\r?\n/, "");
      } else {
        var nl = probe.indexOf("\n");
        var first = (nl < 0 ? probe : probe.slice(0, nl)).replace(/\s+$/, "");
        if(first === headTrim || segHeadKey(first) === segHeadKey(headTrim)){
          bodyRaw = nl < 0 ? "" : probe.slice(nl + 1);
        }
      }
    }
    // 用户 m12780 第 ② 条：动态段自己就是一张注入卡，序号接着 ③ 里的真实消息往下排。
    var no = (idx === "" || idx === null || idx === undefined) ? "" : (idx + " · ");
    // 用户 m15963 第 4 条：动态段拆开后，卡头主标题就是它自己的「## 标题」，
    // 内部段名（dynamic_tail / time）对用户没意义，有标题时不再挂小 chip。
    // G5（v25）：卡头/标签里的插件 ID 换成商店标题；正文、原文和对照档一字不动（剥离标题仍用 raw head）。
    var titleHead = segPluginTitle(head);
    var titleLabel = segPluginTitle(label);
    var rawSource = String(m.source || "").trim();
    var titleSource = rawSource ? segPluginTitle(rawSource) : "";
    var sourceChip = (titleSource && !/^(plugin|system|framework|user)$/.test(titleSource) &&
      titleSource !== titleHead && titleHead.indexOf(titleSource) !== 0 &&
      titleSource !== titleLabel && titleLabel.indexOf(titleSource) !== 0) ? titleSource : "";
    var hd = "<span class='rq seg'>" + no + (isDyn ? "动态段" : "插件注入") + "</span>" +
             (titleHead
               ? "<span class='segname'>" + esc(titleHead) + "</span>" +
                 ((isDyn || titleLabel === titleHead || segKeyRedundant(titleHead, titleLabel)) ? "" : "<span class='chb segkey'>" + esc(titleLabel) + "</span>")
               : "<span class='segname'>" + esc(titleLabel) + "</span>") +
             (sourceChip ? "<span class='chb segkey'>" + esc(sourceChip) + "</span>" : "") +
             (name === "alife_memory" && mode === "pretty" ? segStylePill() : "") +
             (mode !== "raw" && m.kind !== "handoff" && m.relocatedReminder && m.relocatedReminder.kind === "framework"
               ? reminderBadge(m.relocatedReminder) : "") +
             "<span class='k'>" + raw.length + " 字</span>" +
             (mode !== "pretty" ? "<span>原文</span>" : "");
    var body;
    if(mode === "pretty"){
      body = (name === "alife_memory" && segStylePref() === "alife" && segAlifeHtml(bodyRaw)) || segPrettyHtml(bodyRaw, name);
      body += mediaHtml({media:media}, mode);
    } else {
      var legacyComparison = mode === "mixed" && typeof original === "string" && !m.observationId;
      var shown = legacyComparison ? esc(compareTrim(comparisonSegment(m))) + mediaLinks(m) : segmentRawHtml(m);
      // HTML parsers remove the first LF directly after a <pre> start tag.
      if(shown.charAt(0) === "\n") shown = "<span></span>" + shown;
      body = "<pre class='" + (mode === "mixed" ? "mono rawtxt" : "rawblk rawtxt") + "'>" + shown + "</pre>";
    }
    return "<div class='mc seg'><div class='mc-hd'>" + hd + "</div>" +
           "<div class='mc-bd'>" + reminderLabels(m, mode) + body + "</div></div>";
  }
  function msgCards(m, idx, mode, ts, grp, tail){
    mode = mode || VIEW;
    if(m && m.tool_media && mode !== "raw") return toolMediaHtml(m, mode);
    var note = rawNoteHtml(m, mode);
    // 用户 m09986 第 3 条：插件注入段走自己的卡，别当 user 消息铺一坨 JSON。
    if(m && m.seg) return note + segCardHtml(m, idx, mode, ts, grp, tail);
    // 原文模式照旧走窗口消息那张卡（上面那条注入段自己会处理 raw）。
    if(mode === "raw") return note + windowMsgHtml(m, idx, ts, tail);
    if(m.role === "user" && mode === "pretty"){
      // v4.32：先拆原始各段；markdown 图片地址留给该段 botCard 提取。
      var parts = splitMetaAll(String(m.text || "").replace(/\\n/g, "\n"));
      if(parts.length > 1){
        // 整条聚合媒体无 per-mid 证明：不按图片占位猜 owner，不跨 owner 去重。
        var d = displayOf(m), neutral = uniqueOwnerMedia(d.own.concat(d.unassigned));
        var h = "";
        parts.forEach(function(q, qi){
          var body = String(q.body || "").replace(/\s+$/, "");
          if(!body && !q.meta.reply && !q.meta.fwd && !q.meta.card && !q.meta.file &&
             !(qi === 0 && m.files && m.files.length)) return;
          var part = mcHtml({ role: "user", text: body, raw: body, media: [],
                        mdp_reminders: remindersInPart(m.mdp_reminders, body, m.text),
                        display: { own_media_known: false, own_media: [], unassigned_media: [], direct_reply: null, source: "unknown" },
                        files: (qi === 0 ? (m.files || null) : null),
                        chars: visLen(tidyBody2(body, false)), tools: 0, tool_call_id: "" },
                      idx, mode, "", q.meta, shortTs(q.meta.ts || ""), grp,
                      (qi === parts.length - 1 ? (tail || "") : ""));
          if(grp && q.meta.reference){
            part = "<div class='mgrp user ref-only'>" +
              grpHeadHtml("user", q.meta.name, q.meta.uid, q.meta.you, "", 0, "reference", q.meta.gnick) + part + "</div>";
          }
          h += part;
        });
        h += unassignedMediaHtml(neutral, mode);
        return note + h;
      }
    }
    return note + mcHtml(m, idx, mode, "", null, ts, grp, tail);
  }

  // 待发条目（攒着还没进历史的那些）也走同一套卡片。
  // 之前这里另写了一套：bot 的回复不过 parseAssistant、原文档还会落到
  // 「(非文字消息)」，窗口页和请求页同一类东西长两个样（用户 m27043）。
  // 待发的原文：bot 的 raw 是空串（只有 text、没时间），user 的 raw 还带着
  // 框架的长格式时间 [Oct 20 2026 23:48 Tue]。原文模式要跟历史一个长相，
  // 统一压成 [HH:MM] 开头（用户 m30252 第 2 条）
  function pendRaw(m){
    // 用户第 3 条：对照模式的「待发原文」得跟后端真正拼给模型的文本一致，
    // 框架的长格式时间（[Oct 23 2026 22:55 Fri] / ISO）统一压成 [HH:MM]，
    // 口径跟后端 window/manager.py 的 shrink_timestamp 一样
    var rt = rawOf(m) || "";
    var hh = m.ts ? fmtTime(m.ts).slice(6, 11) : "";
    if(!hh) return rt;
    // 长格式有两版：[Oct 20 2026 23:48 Tue]（raw_line_of）和 [2026-10-23 21:30:56]（ISO）
    var long = rt.match(/^\[(?:[A-Za-z]{3} \d{1,2} \d{4} \d{1,2}:\d{2}(?: [A-Za-z]{3})?|\d{4}-\d{1,2}-\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\]\s*/);
    if(long) return "[" + hh + "] " + rt.slice(long[0].length);
    if(!/^\[\d{1,2}:\d{2}\]/.test(rt)) return "[" + hh + "] " + rt;
    return rt;
  }

  function pendCards(m, idx, mode, grp, blacklistMode){
    // 用户第 3 条：对照档（原文 ↔ 美化）里的「待发原文」走 pendRaw，
    // 别把 [Oct 23 2026 …] [message_id: …] 这种框架内部格式原样铺出来
    mode = mode || VIEW;
    var isBot = (m.mark === "bot");
    // 后端 push_pending 已经 strip 过，但热重载前推进来的老条目还带框架残留空格，
    // 前端再兜一层，不然字数会多算 1（用户 m32956 图1：显示 6 字其实 5 字）
    var t = (m.text === undefined || m.text === null) ? "" : String(m.text).trim();
    var raw = mode === "pretty" ? displayTextOf({ raw: m.raw, text: t }) : rawOf({ raw: m.raw, text: t });
    // 待发的正文优先用带 meta 段的那份：历史卡能显示「时间 昵称 #id」是因为
    // text 里带着 [HH:MM] [message_id: …] [user_nickname: …]，待发的 text
    // 是洗过的正文，只有 raw 里才有这些，不用 raw 就少一头（用户 m27043）
    var shown = (String(raw).indexOf("[message_id:") >= 0 ||
                 String(raw).indexOf("[user_nickname:") >= 0) ? raw : t;
    // 待发条目后端给的是 media_refs（[{path,mime}]），跟历史项的 media 统一一下
    var mrefs = (m.media_refs && m.media_refs.length) ? m.media_refs
              : (m.media_path ? [{ path: m.media_path }] : []);
    // v3.24（用户 m45932 第4条）：纯表情的待发条目既没有正文、也没有可显示的图
    //（QQ 表情只有个 emoji id，media_refs 是空的），卡片就只剩一个空气泡。
    // 用类型名兜一句话，至少能看出「这儿有条表情」。
    if(!String(t).trim() && !mrefs.length && m.media){
      shown = "[" + (MEDIA_LABEL[m.media] || "消息") + "]";
    }
    // 用户第 3 条（对照模式的「待发原文」不是真正发出去的样子）：
    // 后端 push_pending 存的是框架长格式 [Oct 23 2026 22:55 Fri] [message_id: …] …，
    // 而真正拼给模型的那份在发出去前被 shrink_timestamp 压成了 [22:55] 开头
    // （decision/engine.py:676 / window/manager.py:547），历史卡的原文也是 [22:55]。
    // 这里用 pendRaw 把待发原文压成同一长相，否则上下两张卡一个 [22:52] 一个
    // [Oct 23 2026 22:55 Fri]，看着像两套格式（对照档 mixed 用的就是这个 raw）。
    var rawShown = pendRaw({ raw: m.raw, text: t, ts: m.ts });
    // v3.63（用户 m18492 图1）：只发了一张图/一个表情的待发，正文是空的，原文与对照档就只剩一个 [17:51]，
    // 看着像消息丢了。原文里补一个占位，跟模型真正看到的文本对齐（美化档本来就有这段兜底）。
    // 判「这条没有正文」不能只看原文——原文里还有 [message_id] / 昵称 / 结尾那个竖线，
    // 按剥掉时间戳后的长度判会永远判成有正文（t 才是真正给人看的那份正文）。
    var noBody = !String(t).trim();
    var mediaTag = "[" + (MEDIA_LABEL[m.media] || "图片") + "]";
    if(noBody && mrefs.length){
      rawShown = String(rawShown).trim() + " " + mediaTag;
    }
    // 纯转发条目没有正文（t 为空）：visLen 按口径也不把 [Forward …] 里的内容算字，
    // 所以这里 chars 就是 0，卡片不挂字数标签——是对的，别为了「有数字」硬凑
    // （用户 m02693 第 3 条：待发不能漏掉这条，字数不是重点）。
    // 原文档（raw 档）走的是 vm.text，不再读 raw：这里也要补上同一个占位，否则还是只剩一个时间
    var vmText = (mode === "raw" && noBody && mrefs.length) ? mediaTag : shown;
    var vm = { role: isBot ? "assistant" : "user", text: vmText, raw: rawShown, media: mrefs, burst_members: m.burst_members,
               mdp_reminders: m.mdp_reminders,
               display: m.display,
               who: isBot ? (m.name || m.sender || "") : "",
               chars: visLen(t), tools: 0, tool_call_id: "" };
    var tags = (isBot ? "<span class='chb'>刚发出</span>"
                      : "<span class='chb tag pendtag'>待发</span>") +
               (m.media && !(m.files && m.files.length) ? "<span class='chb'>" + esc(MEDIA_LABEL[m.media] || m.media) + "</span>" : "") +
               (isBot ? "" : markBadge(m.mark));
    // 时间口径跟历史卡一样只给 HH:MM（fmtTime 带日期和秒，太吵）
    // 组内：标签（刚发出/待发/计入）挪到行尾，头部只留时间
    var full = m.ts ? fmtTime(m.ts) : "";
    var h = mcHtml(vm, idx, mode, grp ? "" : tags, null, grp ? full : full.slice(6, 11), grp, grp ? tags : "", true);
    // user 的待发还是虚线框着：它确实还没进历史；bot 的已经发出去了，不框
    return isBot || blacklistMode === "reference" ? h : h.replace(/^<div class='mc /, "<div class='mc pend ");
  }

  function noticeLabelOf(m){
    var given = String(m && (m.notice_label || m.notice_kind || m.noticeKind) || "").trim();
    if(given) return given;
    var txt = String((m && (m.raw || m.raw_original || m.text || m.content)) || "");
    if(/\[Poke\b|戳了戳|戳一戳|拍了拍|捏了捏/i.test(txt)) return "戳一戳";
    if(/贴表情|表情回应|reaction|set_input_status/i.test(txt)) return "贴表情";
    if(/撤回|recall/i.test(txt)) return "撤回消息";
    if(/禁言|mute|\bban\b/i.test(txt)) return "禁言";
    if(/Subagent turn finished\b/i.test(txt)) return "子代理完成";
    return "通知";
  }
  function noticeDetailOf(m){
    var d = String((m && m.notice_detail) || "").trim();
    if(d) return d;
    var t = String((m && m.text) || "").trim();
    if(t) return t;
    var raw = String((m && (m.raw_original == null ? m.raw : m.raw_original)) || "").trim();
    if(!raw) return "";
    var body = raw.replace(/^\s*\[[^\]]*\]\s*Notice\s*\[[^\]]*\]\s*\|\s*/i, "").trim();
    return body.length > 160 ? body.slice(0, 160) + "…" : body;
  }
  function exclusionReason(m){
    var reason = String(m.reason || m.skip_reason || "");
    var type = String(m.media_kind || "");
    if(reason === "file" || !reason && type) return MEDIA_LABEL[type] || type || "文件";
    if(reason === "blacklist") return "已拉黑";
    if(reason === "notice") return noticeLabelOf(m);
    // 视频卡片按设置没进上下文：跟 file / blacklist 一样给个说得清的名字
    if(reason === "link_card") return "视频卡片";
    if(reason === "unsupported") return "不支持的消息类型";
    return reason || "未记录原因";
  }
  function exclusionText(m){
    var raw = rawParts(m.raw_original == null ? m.raw : m.raw_original);
    var text = rawParts(m.text == null ? m.content : m.text);
    if(!raw && !text && m.type) return safePartText(m);
    return !raw || raw === "(空)" ? text : !text || raw.indexOf(text) >= 0 ? raw : raw + "\n" + text;
  }
  function exclusionMarkup(m, index, mode){
    return "<div class='mgrp user'>" + skipCards(m, index, mode, true) + "</div>";
  }

  // 用户 task-10 第 8 条：没进上下文的内容默认折叠，占位行留在卡里（名字 + 两枚标签 + 展开）。
  // 正文（视频/文件卡或原文）包进 data-foldbody，展开/收起交给 app.js 的 toggleFold，
  // 虚线卡和斜纹遮罩都不动；没有正文时不折，免得出现点了没反应的按钮。
  function foldSkipBody(h, ph, key){
    var s = String(h == null ? "" : h);
    var open = "<div class='mc-bd'>", close = "</div></div>";
    var at = s.indexOf(open);
    if(at < 0 || s.slice(-close.length) !== close) return s;
    var inner = s.slice(at + open.length, s.length - close.length);
    if(!inner.trim()) return s;
    return s.slice(0, at + open.length) + ph +
           "<div class='skip-bd' data-foldbody='" + key + "' style='display:none'>" + inner + "</div>" +
           close;
  }
  // 用户 m5411：被「文件/视频不进上下文」挡下来的消息单独画一张虚线卡，挂「未进入上下文」标签。
  // 它不在窗口里、也不在待发里，只是让页面能看出「这条我收到了，但没给模型看」。
  function skipCards(m, idx, mode, grp){
    mode = mode || VIEW;
    var reason = String(m.reason || m.skip_reason || "");
    var isNotice = reason === "notice";
    var noticeDetail = isNotice ? noticeDetailOf(m) : "";
    var exact = exclusionText(m);
    var t = rawParts(m.text).trim();
    var kind = String(m.media_kind || "");
    var files = Array.isArray(m.files) ? m.files : [];
    var names = [];
    files.forEach(function(f){
      var nm = String((f && f.name) || "").trim();
      if(nm) names.push(nm);
    });
    // 视频元素不在 files 里（file_refs_of 只收 File），名字只在 raw 的 [Video name: …] 里
    if(!names.length){
      var nmRaw = String(m.raw || "").match(/\[(?:Video|File|视频|文件)\s+name:\s*([^\]\(]+)/i);
      if(nmRaw) names.push(nmRaw[1].trim());
    }
    var body = t;
    if(!body && names.length) body = names.join("、");
    if(!body && kind) body = "[" + (MEDIA_LABEL[kind] || "文件") + "]";
    if(isNotice && mode === "pretty") body = String(t || "").trim() || noticeDetail;
    var hasContent = !!(String(exact || "").trim() || String(t || "").trim() ||
      String(body || "").trim() || String(noticeDetail || "").trim());
    var rawShown = exact || body || noticeDetail || "";
    // 图6：美化档的正文源。原文本为空（纯视频 / 纯文件）时把带元数据的整行交给 mcHtml，
    // splitMetaAll 会拆出 [Json card …] / [Video name: …] / [File name: …] 再画成卡片；
    // 其余情况沿用清洗过的 body。原文档/对照档仍走 rawShown，查看原文的能力不变。
    var prettySrc = t ? body : (exact || body);
    var full = m.ts ? fmtTime(m.ts) : "";
    // 组内（grp）时 mcHtml 的时间是从正文的 [时间] 元数据里取的，跳过卡没有正文，
    // 这里补一个 [MM-DD HH:MM]，否则卡片左上角的时间列是空的。
    // 历史消息没有 ts、只有正文开头的 [HH:MM]；拉黑等被标 skip 的消息走不到
    // mcHtml，这里兜底从原文时间头取，避免左列空白。
    if(!full){
      var headSrc = rawParts(m.raw_original == null ? m.raw : m.raw_original);
      if(!headSrc) headSrc = rawParts(m.text);
      headSrc = String(headSrc || "");
      var ht = headSrc.match(/^\s*\[(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}:\d{2})(?::\d{2})?\]/);
      if(ht) full = ("0" + ht[2]).slice(-2) + "-" + ("0" + ht[3]).slice(-2) + " " + ht[4];
      else if((ht = headSrc.match(/^\s*\[(\d{1,2}-\d{1,2})\s+(\d{1,2}:\d{2})\]/))) full = ht[1] + " " + ht[2];
      else if((ht = headSrc.match(/^\s*\[(\d{1,2}:\d{2})\]/))) full = ht[1];
    }
    var stamp = (full.match(/\d{1,2}-\d{1,2} \d{1,2}:\d{2}/) || [""])[0];
    if(!stamp && full){
      var htOnly = String(full).match(/^\s*(\d{1,2}:\d{2})/);
      if(htOnly) stamp = htOnly[1];
    }
    var shown = (mode === "raw") ? rawShown : body;
    if(grp && stamp && mode !== "raw") shown = "[" + stamp + "] " + shown;
    // 用户 m30556 图2：美化档里 kind 分支的正文是 prettySrc（不含时间头），mcHtml 的
    // user 分支只从正文里取 p.meta.ts，所以视频卡左上角一直是空的。组内把真实
    // 时间补回正文头，跟普通消息同一个口径。
    var prettyText = prettySrc;
    if(grp && stamp) prettyText = "[" + stamp + "] " + prettyText;
    // 用户 m30556 图7：被拉黑的消息 media_kind 为空，原来落到 <pre> 原文分支，
    // 之前的美化（@ 提及、图片标记）就没了。用完整原文行走 mcHtml，保留原美化。
    var isBlacklist = reason === "blacklist";
    var beautifySkip = mode === "pretty" && !isNotice && (!!kind || isBlacklist);
    if(isBlacklist && exact) prettyText = exact;
    var vm = { role: "user", text: beautifySkip ? prettyText : shown, raw: rawShown,
               media: [], display: m.display, who: "",
               chars: 0, tools: 0, tool_call_id: "" };
    // 用户 m32048 第 4 条：被拉黑挡下来的那条，标签写「拉黑」而不是媒体类型——
    // 它跟文件那条一样没进上下文，但原因不同，混在一起看不出为什么。
    var tags = "<span class='chb tag skiptag'>未进入上下文</span>" +
               "<span class='chb'>" + esc(exclusionReason(m)) + "</span>" +
               (m.source ? "<span class='chb'>" + esc(m.source) + "</span>" : "");
    // 用户 task-10 第 8 条：这两枚标签原来当 tailExtra 挂到正文末尾——跳过卡整段只有一张
    // 卡时 chipInto 走 chip-line，卡片在左、标签飘在卡右边的外面，看着跟卡脱开；现在收进
    // 卡内占位行。同一改动把没进上下文的内容默认折叠起来：占位行先给出内容名（文件名 /
    // 视频 / 正文首句），点「展开」才看原文或视频卡，虚线卡和斜纹遮罩都不变。
    // 本次反馈：拉黑跳过项也走这张统一占位卡，不再走旧的组头 + msgCards 路径。
    var phName = names.length ? names.join("、") : "";
    if((m.reason || m.skip_reason) === "blacklist") phName = String(m.name || m.sender || "被拦截的消息");
    if(!phName && kind) phName = MEDIA_LABEL[kind] || "";
    if(isNotice){
      var senderName = String(m.name || m.sender || "").trim();
      phName = noticeLabelOf(m) + (senderName && senderName !== noticeLabelOf(m) ? " · " + senderName : "");
    }
    if(!phName) phName = String(body || exact).replace(/^\s*\[[^\]]*\]\s*/, "").trim().slice(0, 60);
    var phIcon = (kind === "video" || kind === "link_card" || (m.reason || m.skip_reason) === "link_card") ? "🎬" : (kind === "file" ? "📎"
                 : (kind === "image" ? "🖼" : (kind ? "📄" : "💬")));
    var foldKey = "sk" + ((idx === "" || idx === null || idx === undefined) ? "x" : idx);
    // v20 G8：没有任何可展示正文（exact/body/notice_detail 都空）时只留单行标题条，
    // 绝不再把占位词填进 <pre>，也不画无意义的展开/收起按钮。
    if(!hasContent){
      return "<div class='mc skip'><div class='mc-bd'><div class='skip-ph'>" +
        "<span class='skip-icon'>" + phIcon + "</span>" +
        "<span class='skip-t'>" + esc(phName || "未进入上下文的消息") + "</span>" +
        tags + "</div></div></div>";
    }
    var ph = "<div class='skip-ph'>" +
             "<span class='skip-icon'>" + phIcon + "</span>" +
             "<span class='skip-t'>" + esc(phName || "未进入上下文的消息") + "</span>" +
             (grp ? tags : "") +
             "<button type='button' class='mini skip-fold' data-context-fold='skip:" +
             esc(m.mid || contextIdentity(rawShown + "|" + m.ts)) + "' data-fold='" + esc(foldKey) + "'>展开</button>" +
             "</div>";
   var h;
   if(beautifySkip){
     h = mcHtml(vm, idx, mode, grp ? "" : tags, null, grp ? full : full.slice(6, 11), grp, "", true);
      // 图6：mcHtml 已经把视频卡/文件卡/分享卡画在 mc-bd 里了，绝不能再把整条 exact
      // （时间戳 + message_id + [Json card …]）塞回卡片尾部当原文泄漏。
   } else {
      var hdTs = stamp ? ((grp && mode === "pretty") ? tsBlock(stamp, true) : esc(stamp.slice(-5))) : "";
      h = "<div class='mc user'><div class='mc-hd'>" + hdTs + (grp ? "" : tags) +
          "</div><div class='mc-bd'><pre class='mono rawtxt'>" + esc(rawShown) + "</pre></div></div>";
    }
    h = foldSkipBody(h, ph, foldKey);
    return h.replace(/^<div class='mc /, "<div class='mc skip ");
  }

  // 原文档只做视觉排版，文本一律原样：后端给了 raw 就用 raw
  // （多模态数组照样按 JSON 打印），没有才退回 text（用户 m22917）。
  // 多模态 content 是数组：原文档要的是「模型看到的那段文字 + 这里有一张图」，
  // 不是把整个 part 字典打出来。直接 JSON.stringify 的话，每条带图消息后面都拖着
  // {"type":"kira_image_ref","path":"session_media/<hash>/…","mime_type":…}（用户 m29826 图3）
  // 用户 2026-12-15：块底空出一大片、每条消息末尾都拖着空行——显示时只收掉末尾换行，
  // 文字一个字不动（它们只是段落分隔，留着屏幕上看就是空行）。
  function rawTrimTail(s){ return String(s == null ? "" : s).replace(/\n+$/, ""); }
  // A render owns its URLs. Only actual media parts receive a preview, never literal text.
  function rawPictures(aliases){
    var urls = [];
    return {
      link: function(part, local, label){
        var p = mediaPathFor(part.path, local, aliases);
        var name = label || "图片";
        if(!p) return "[" + name + "]";
        var n = urls.push(API + "/media?path=" + encodeURIComponent(p) + (ctxSid ? "&sid=" + encodeURIComponent(ctxSid) : "")) - 1;
        return "<span class='raw-pic' role='button' tabindex='0' style='text-decoration:underline;cursor:pointer' data-raw-pic='" + n + "'>[" + name + "]</span>";
      },
      bind: function(root){
        if(!urls.length || !root) return;
        root.querySelectorAll("[data-raw-pic]").forEach(function(node){
          var url = urls[Number(node.getAttribute("data-raw-pic"))];
          if(url) node.setAttribute("data-img", url);
          node.removeAttribute("data-raw-pic");
        });
      }
    };
  }
  function mediaPathFor(path, local, aliases){
    var p = typeof path === "string" && !/^\s*(?:data|base64|javascript):/i.test(path) ? path : "";
    if(!p) return "";
    var alias = (local && local[p]) || (aliases && aliases[p]);
    return typeof alias === "string" && alias && !/^\s*(?:data|base64|javascript):/i.test(alias) ? alias : p;
  }
  function displayMedia(rows, aliases){
    if(!Array.isArray(rows)) return [];
    if(!aliases) return rows;
    return rows.map(function(r){
      var p = typeof r === "string" ? r : (r && r.path);
      var dest = mediaPathFor(p, aliases);
      return !dest || dest === p ? r : Object.assign({}, typeof r === "string" ? {} : r, {path:dest, missing:false});
    });
  }
  function rawParts(v, pictures, aliases){
    function text(t){ return pictures ? esc(t) : t; }
    if(typeof v === "string") return text(safePartValue("", v));
    if(v === null || v === undefined) return "";
    if(Array.isArray(v)){
      var out = [];
      var prevText = "", inFwd = false, sticker = false;
      v.forEach(function(it){
        if(!it || typeof it !== "object"){ prevText = safePartText(it); out.push(text(prevText)); return; }
        var tp = it.type || "";
        if(tp === "text" || tp === "input_text" || tp === "output_text"){
          var seg = String(safePartValue("text", it.text) || "");
          out.push(text(seg));
          prevText = seg;
          if(seg.indexOf("[Forward") >= 0) inFwd = true;
          sticker = /\[(?:同表情|表情) #\d+\]\s*$/.test(seg);
        }
        else if(tp === "image_url" || tp === "image" || tp === "kira_image_ref" || tp === "input_image"){
          // 用户本轮图8：表情图前已经用 [表情 #N] 编号，占位就写 [表情]（本身可点开原图）。
          if(sticker){ sticker = false; out.push(pictures ? pictures.link(it, aliases, "表情") : "[表情]"); return; }
          // 图8 兜底：没有编号的展示投影里，宿主自己就在图前写了「[表情]」——把那个占位变成可点开原图的
          // 表情占位，不再另补一个 [图片]（重载或换了轮次后旧快照只剩展示投影）。
          if(/(?:^|[\s|])\[表情\]\s*$/.test(prevText)){
            var lastOut = out[out.length - 1];
            if(typeof lastOut === "string" && /\[表情\]\s*$/.test(lastOut)){
              out[out.length - 1] = lastOut.replace(/\[表情\]\s*$/, "") + (pictures ? pictures.link(it, aliases, "表情") : "[表情]");
              return;
            }
          }
          // 用户本轮图6：转发正文里已经逐张写了 [图片]，附图的 [图片] 不再重复一遍。
          if(inFwd && /〔(?:同)?图 #\d+〕\s*$/.test(prevText)) return;
          out.push(pictures ? pictures.link(it, aliases) : "[图片]");
        }
        else if(tp === "input_audio" || tp === "audio") out.push("[语音]");
        else out.push(text(safePartText(it)));
      });
      // 用户 2026-12-15：请求里文字片段与图片片段本来就是直接相连的，中间没有换行；
      // 以前用换行拼，页面上每张图都另起一行。现在按请求原样直接相连。
      return out.join("");
    }
    if(v && typeof v === "object" && v.type) return rawParts([v], pictures, aliases);
    return text(safePartText(v));
  }

  // bot 消息进原文/对照时统一成「[HH:MM] 【名字】 正文」这一种头：
  // 老记录被前缀过两次（[22:42] [桃华] [22:42] …，用户 m51324 图1），
  // 回补的消息又完全没有头（图2/图3）。两种都在这里归一化。
  // v4.27（用户 m22571）：原文里的决策注记一律用它的固定名，不许顶 bot 的名字。
  // who 是显示名（樱井桃华），name 才是「对当前聊天消息的决策建议」。
  function noteNameOf(m){
    if(!m) return "";
    if(m.decnote === true) return DEC_NOTE_NAME;
    var nm = String(m.name || ""), wh = String(m.who || "");
    if(nm === DEC_NOTE_NAME || wh === DEC_NOTE_NAME) return DEC_NOTE_NAME;
    return nm || wh;
  }

  function botRawHead(t, name, ts){
    var s = String(t == null ? "" : t), times = [], names = [], m, k;
    name = String(name || "");
    for(k = 0; k < 5; k++){
      if((m = s.match(/^\s*\[(\d{1,2}:\d{2})\]\s*/))){ times.push(m[1]); s = s.slice(m[0].length); continue; }
      if(name && (m = s.match(/^\s*(?:\[([^\[\]\n]{1,24})\]|【([^】\n]{1,24})】)\s*/)) && (m[1] || m[2]) === name){
        names.push(m[1] || m[2]); s = s.slice(m[0].length); continue;
      }
      break;
    }
    var hh = times[0] || (/^\d{1,2}:\d{2}$/.test(String(ts || "")) ? ts : "");
    var nm = names[0] || name;
    // v3.93（用户 m07570 图4）：bot 的原文本身就长这样——「<msg …>[名字] <text>…」，
    // 前面再补一次名字就成了「[21:25] [樱花桃华] <msg …>[樱花桃华] <text>…」。
    // <msg> 里已经带了同一个名字，就不再补。
    if(nm && /^\s*<msg\b/.test(s)){
      var head300 = s.slice(0, 300);
      if(head300.indexOf(">[" + nm + "]") >= 0 || head300.indexOf(">【" + nm + "】") >= 0) nm = "";
    }
    return (hh ? "[" + hh + "] " : "") + (nm ? "【" + nm + "】 " : "") + s;
  }

  function rawOf(m){
    if(!m) return "";
    // raw 是空串也要回落 text：bot 的待发条目 raw 就是 ""，不回落就整条变空白（用户 m26991）
    var v = m.raw;
    if(v === undefined || v === null || v === "") v = m.text;
    return rawContent(v);
  }

  // 原文模式里的 tool_calls 行：跟请求页原文逐字一致，bot 上一轮调了什么在窗口里也看得见（用户 m32644/m32663）
  function tcRawLine(m){
    if(m && Array.isArray(m.tool_calls) && m.tool_calls.length) return "[tool_calls] " + JSON.stringify(m.tool_calls);
    var tc = tcOf(m);
    if(!tc.length) return '';
    var arr = [];
    for(var i = 0; i < tc.length; i++){
      var c = tc[i] || {};
      arr.push(c.function ? c : {id:c.id || c.tool_call_id || "", type:c.type || "function",
        function:{name:c.name || "", arguments:c.args === undefined ? c.arguments : c.args}});
    }
    return '[tool_calls] ' + JSON.stringify(arr);
  }
  function rawRowLabel(m, role){
    var label = role || m.role || "user";
    if(m.tool_media) label += " · 工具附图";
    if(m.role === "tool" && m.name) label += " · " + m.name;
    if(m.seg) label = (m.seg === "dynamic_tail" ? "动态·" : "注入·") + m.seg;
    if(m.tool_call_id) label += " · tool_call_id: " + m.tool_call_id;
    if(m.raw_note) label += " · " + m.raw_note;
    return label;
  }
  function rawNoteHtml(m, mode){
    if(!m || !m.raw_note) return "";
    if(mode === "pretty" && m.raw_note === "未匹配此轮决策请求，显示窗口消息") return "";
    return "<div class='hint' role='note'>" + esc(m.raw_note) + "</div>";
  }

  function toolLineHtml(label, body){
    return "<div class='mc tool'><div class='mc-bd'><div class='mixnote'>" + esc(label) + "</div>" + body + "</div></div>";
  }
  function toolMediaHtml(m, mode, inGroup){
    if(mode === "pretty" && m.pretty_in_message) return "";
    var refs = m.media && m.media.length ? m.media : (m.media_refs || []);
    var html = mode === "pretty" ? thumbsHtml(displayMedia(refs, m.media_aliases)) : "";
    if(!html) html = "<div class='mono rawtxt'>" + (m.raw_pictures ? rawExactOf(m, m.raw_pictures) : esc(rawExactOf(m))) + "</div>";
    var label = mode === "mixed" ? "工具附图 · 请求角色 " + (m.role || "user") : "工具附图";
    var line = toolLineHtml(label, rawNoteHtml(m) + html);
    return inGroup ? line : "<div class='mgrp tool'>" + line + "</div>";
  }
  function windowMsgHtml(m, idx, ts, tail){
    if(VIEW === "raw"){
      var legacyBot = m.role === "assistant" && m.raw_original == null && !Array.isArray(m.raw);
      var rt = legacyBot ? rawOf(m) : rawExactOf(m);
      if(legacyBot) rt = botRawHead(rt, noteNameOf(m) || m.who || m.name || "", ts);
      // v3.63（用户 m18492 图2）：原文档同样补工具调用原文
      var tcl2 = (m.role === "assistant") ? tcRawLine(m) : "";
      if(tcl2) rt = String(rt).replace(/\s+$/, "") + "\n" + tcl2;
      return "<div class='rlm'><span class='rl'>" + esc(rawRowLabel(m)) +
             (m.pending ? " · 待发" : "") + "</span>\n" +
             esc(rt || "(空)") + "</div>";
    }
    return mcHtml(m, idx, VIEW, "", null, ts);
  }

  // 重画完把整页滚动位置放回去。下一帧再放：innerHTML 之后要等一次布局，
  // 同步设置有时会被随后的高度变化再夹一次。
  // 切档位（美化/对照/原文）时同一批消息的高度能差两千多像素：原文档每条都摊开全文，
  // 死守绝对 scrollY 会让视口落到完全不相干的消息上，看起来就是「闪了一下」（用户 m41961）。
  // 这种时候改按「视口在面板里的相对位置」放：切之前记 0~1 的比例，重画后换算成新位置。
  var winAnchor = null;
  // 进快照前的绝对滚动位置：快照页比实时窗口短，退出时按比例换算会偏，
  // 直接按原数值回去（用户 m42220 的「看快照后回不到原处」）。
  var ctxSnapReturnY = null;
  // mode: "view" = 同一批消息换排版（切档位），按比例锚定；
  //       "snap" = 换成另一批消息（点柱子看快照），整页位置保持不动。
  function grabWinAnchor(mode){
    var box = document.getElementById("ctx-window");
    if(!box) return;
    var r = box.getBoundingClientRect();
    var h = r.height || 0;
    if(h <= 0){ winAnchor = null; return; }
    // 面板整个在视口下方（视口还停在概览/会话列表那边）时没有「面板内位置」可言，
    // 按 0 算会把视口硬拖到面板顶部——从页面顶部点柱子就被往下弹 246px（用户 m42220）。
    if(r.top >= 0){ winAnchor = null; return; }
    var v = (-r.top) / h;
    winAnchor = { mode: mode || "view", a: v > 1 ? 1 : v };
  }

  function restoreWinScroll(y){
    var box = document.getElementById("ctx-window");
    if(box && winAnchor != null){
      var anchor = winAnchor; winAnchor = null;
      requestAnimationFrame(function(){
        var r = box.getBoundingClientRect();
        var h = r.height || 0;
        var want;
        if(anchor.mode === "snap"){
          // 点柱子换的是另一批消息（快照），不是同一批的排版变化：整页滚动位置保持不动，
          // 只在面板缩到视口上方时夹回来，免得视口落到面板下方去（用户 m40932 / m42220）。
          want = (typeof y === "number" && y > 0) ? y : (window.scrollY || 0);
          var top = (window.scrollY || 0) + r.top;
          if(h > 0 && top + h < want + 80) want = Math.max(0, top + h - 80);
        } else {
          if(h <= 0) return;
          want = (window.scrollY || 0) + r.top + anchor.a * h;
          if(want < 0) want = 0;
        }
        var max = Math.max(0, (document.documentElement.scrollHeight || 0) - window.innerHeight);
        // 快照比实时窗口短时页面滚不到原位置，浏览器会把 scrollY 夹到新的底部。
        // 这里不去垫高面板补足——垫出来的就是用户 m42220 抱怨的「底部一大片空白」；
        // 保持位置交给退出快照时的 ctxSnapReturnY 原样回去。
        var target = Math.min(want, max);
        if(Math.abs((window.scrollY || 0) - target) > 2) window.scrollTo(0, target);
      });
      return;
    }
    if(!y) return;
    // 双帧再放：切页那一帧文档高度还在变（请求表刚显示、窗口面板刚清空），
    // 立刻 scrollTo 会被浏览器夹成 0，看起来就是「画面回拉到最顶」（用户 m42220）。
    requestAnimationFrame(function(){
      requestAnimationFrame(function(){
        var max = Math.max(0, (document.documentElement.scrollHeight || 0) - window.innerHeight);
        var target = Math.min(y, max);
        if(Math.abs((window.scrollY || 0) - target) > 2) window.scrollTo(0, target);
      });
    });
  }

  // 退出快照（点绿柱 / 点返回 / 再点同一根柱子）：回到进快照前的绝对位置。
  // 快照态可能被垫高过 min-height，这里一并交给 renderCtxWindow 清掉。
  var SECHD_HTML = "<div class='sec-hd'><span class='pane-sw'>" +
    "<button data-pane='window'>实时窗口</button><button data-pane='rounds'>回复记录</button>" +
    "<button data-pane='decisions'>决策记录</button></span>" +
    "<span class='vsw'><button data-view='pretty'>美化</button><button data-view='mixed'>对照</button>" +
    "<button data-view='raw'>原文</button></span>" +
    // 用户 m00942 第 5 条：切换按钮右边加一个滑动开关，折叠掉没意义的柱子。
    "<span class='sw sw-fold" + (TREND_FOLD ? " on" : "") + "' data-trend-fold='1' " +
    "aria-label='只留裁切、快照和实时柱'><span class='tr'></span></span>" +
    "<span class='grow'></span></div>";

  // v3.62（用户 m18059 第 6 条）：走势图能整块横向滚动后，选中的那根（点旧柱子进来的、
  // 或从请求表点进来的）常落在可视区外，画完把它滚进视野，不然看着像没选中。
  // 用户 m00942 第 3 条：柱子滚到旧日期后点快照会「回弹」——重画整块 innerHTML 会把
  // .trend-in 的 scrollLeft 归零，revealTrendSel 再把选中柱推到右边缘。重画前后把横向
  // 位置接回去，用户看到的就是原地选中。
  function trendScrollX(root){
    var box = root && root.querySelector ? root.querySelector(".trend-in") : null;
    return box ? (box.scrollLeft || 0) : 0;
  }
  function restoreTrendScroll(root, x){
    if(!x) return;
    var box = root && root.querySelector ? root.querySelector(".trend-in") : null;
    if(box) box.scrollLeft = x;
  }

  function revealTrendSel(el){
    if(!el) return;
    requestAnimationFrame(function(){
      var box = el.querySelector(".trend-in") || el;   // v3.63：横向滚动在里层
      var sel = box.querySelector(".bar.sel");
      if(!sel) return;
      var a = sel.getBoundingClientRect(), b = box.getBoundingClientRect();
      if(a.left < b.left) box.scrollLeft -= (b.left - a.left + 8);
      else if(a.right > b.right) box.scrollLeft += (a.right - b.right + 8);
    });
  }

  var scrollingUntil = 0, deferWin = null, deferTimer = 0;
  function isScrolling(){ return Date.now() < scrollingUntil; }
  var DEC_NOTE_NAME = "对当前聊天消息的决策建议";
  function normDecNote(m){
    if(!m || typeof m !== "object" || m.decnote) return m;
    if(String(m.role || "") !== "assistant") return m;
    var nm = String(m.name || m.who || "");
    var raw = String(m.raw || m.text || m.content || "");
    if(nm !== DEC_NOTE_NAME && raw.indexOf("[决策记录]") !== 0) return m;
    var hit = /^\[决策记录\]\s*(\d{1,2}:\d{2})?\s*/.exec(raw);
    var body = hit ? raw.slice(hit[0].length) : raw;
    var o = {};
    for(var k in m){ if(Object.prototype.hasOwnProperty.call(m, k)) o[k] = m[k]; }
    o.decnote = true;
    o.name = DEC_NOTE_NAME;
    o.who = DEC_NOTE_NAME;
    if(o.raw_original == null && hit) o.raw_original = raw;
    o.raw = body;
    o.text = body;
    o.chars = body.length;
    if(hit && hit[1]) o.ts = hit[1];
    return o;
  }

  function toggleMore(more){
    var holder = more.parentNode;
    // 用户 m12463：折起来时「展开/收起」跟字数气泡一起放在 .mc-tail 里，
    // 它前面是气泡不是正文，正文是 .mc-tail 的前一个兄弟。
    if(holder && holder.classList && holder.classList.contains("mc-tail")) holder = holder.parentNode;
    // v4.82（用户 m08672）：引用块的长原话也走同一个按钮，只是折叠的是 .qbody
    var isQuote = more.getAttribute("data-qbody") === "1";
    // 用户 m12198 图1：一条消息被图片切成两段正文时，.mc-bd 里有不止一个 .mono，
    // 以前 querySelector 永远取第一个（没折的那段），点「展开」只是给它又加了一次 clip，
    // 真正折着的第二段没动、按钮文案也不变，看着就是点了没反应。
    // 按钮总是紧跟在它所属的那段后面，先认前一个兄弟节点。
    var body = null;
    var prev = more.previousElementSibling;
    if(prev && prev.classList && prev.classList.contains(isQuote ? "qbody" : "mono")) body = prev;
    if(!body && holder) body = holder.querySelector(isQuote ? ".qbody" : ".mono.clip") ||
                               holder.querySelector(isQuote ? ".qbody" : ".mono");
    if(!body) return false;
    var clipped = body.classList.toggle("clip");
    // 用生成时记下的文案还原（JSON 是「N 行」，普通文本是「N 字」，别拿渲染后的长度糊弄）
    var label = more.getAttribute("data-label") || "展开";
    more.textContent = clipped ? label : "收起";
    // 引用块不参与正文的折叠记忆（它的 data-mi 跟正文不是一套）
    if(isQuote) return true;
    // 记住这一段是展开还是折着，换视图后照样保持（用户 m30252）
    var card = more.closest ? more.closest(".mc") : null;
    if(card && ctxWin){
      var k = (ctxWin.sid || "") + (ctxSnap ? ":snapshot:" + ctxSnap.name : "") + ":" + (card.getAttribute("data-ci") || "") +
              ":" + (more.getAttribute("data-mi") || "");
      foldOpen[k] = !clipped;
    }
    return true;
  }

  // 请求详情里整块收起来（历史动辄几十条，不收起要滚半天）
  var snapCache = {}, snapCacheKeys = [], SNAP_CACHE_MAX = 24;
  function snapCacheKey(sid, name){ return sid + "|" + name; }
  function snapCacheGet(sid, name){
    var k = snapCacheKey(sid, name);
    return Object.prototype.hasOwnProperty.call(snapCache, k) ? snapCache[k] : null;
  }
  function snapCachePut(sid, name, rec){
    if(!sid || !name || !rec) return;
    var k = snapCacheKey(sid, name);
    if(!Object.prototype.hasOwnProperty.call(snapCache, k)){
      snapCacheKeys.push(k);
      while(snapCacheKeys.length > SNAP_CACHE_MAX){ delete snapCache[snapCacheKeys.shift()]; }
    }
    snapCache[k] = rec;
  }
  function fetchRound(sid, name){
    var hit = snapCacheGet(sid, name);
    if(hit){ if(hit.plugin_titles) rememberPluginTitles(hit.plugin_titles); return Promise.resolve({ok: true, record: hit, cached: true}); }
    return get(API + "/request?sid=" + encodeURIComponent(sid) + "&name=" + encodeURIComponent(name)).then(function(d){
      if(d && d.ok && d.record){
        if(d.record.plugin_titles) rememberPluginTitles(d.record.plugin_titles);
        snapCachePut(sid, name, d.record);
      }
      return d;
    });
  }
  // 把选中框立刻挪到刚点的柱子上（真正的数据回来后会整块重画，这里只是先给个回应）
  function markTrendSel(el){
    if(!el || !el.closest) return;
    var box = el.closest(".trend");
    if(!box) return;
    [].slice.call(box.querySelectorAll(".bar.sel")).forEach(function(b){ b.classList.remove("sel"); });
    if(el.classList && el.classList.contains("bar")) el.classList.add("sel");
  }
  // 鼠标扫过柱子就先取一份：一进柱子就排队取（20ms 防抖只留最后一根），
  // 但两次预取之间至少隔 120ms，免得横扫时一口气发十几个请求。
  var snapPrefetchTimer = null, snapPrefetchLast = "", snapPrefetchAt = 0;
  var snapPrefetchNewest = "";
  function prefetchRecentSnaps(){
    if(!ctxSid || !ctxRounds || !ctxRounds.length) return;
    var names = [];
    for(var i = 0; i < ctxRounds.length && names.length < 1; i++){
      var nm = ctxRounds[i] && ctxRounds[i].name;
      if(nm && !snapCacheGet(ctxSid, nm)) names.push(nm);
    }
    if(!names.length) return;
    var sig = ctxSid + "|" + names.join(",");
    if(sig === snapPrefetchNewest) return;
    snapPrefetchNewest = sig;
    var sid = ctxSid;
    names.forEach(function(nm, i){
      setTimeout(function(){
        if(sid !== ctxSid || document.hidden || snapCacheGet(sid, nm)) return;
        try{ fetchRound(sid, nm).catch(function(){}); }catch(e){}
      }, 600 + i * 1200);
    });
  }

  // 剪贴板：navigator.clipboard 在 http://127.0.0.1 下可用；万一被拒（老浏览器 / 没权限）
  // 退回 textarea + execCommand，别让「点了没反应」。
  function copyText(text){
    var s = String(text == null ? "" : text);
    if(!s) return Promise.resolve(false);
    if(navigator.clipboard && navigator.clipboard.writeText){
      return navigator.clipboard.writeText(s).then(function(){ return true; },
                                                  function(){ return legacyCopy(s); });
    }
    return Promise.resolve(legacyCopy(s));
  }
  function legacyCopy(s){
    try{
      var ta = document.createElement("textarea");
      ta.value = s;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.top = "-1000px";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      var ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return !!ok;
    }catch(e){ return false; }
  }

  // 用户 m00942 第 4 条：点编号复制，给个「已复制」的即时反馈（1.2 秒后复原）。
  function copySnapId(el){
    var txt = el.getAttribute("data-snap-id") || "";
    if(!txt) return;
    copyText(txt).then(function(ok){
      if(!ok){ mdAlert("复制失败，编号：" + txt); return; }
      var old = el.textContent;
      el.classList.add("done");
      el.textContent = "已复制";
      setTimeout(function(){ el.classList.remove("done"); el.textContent = old; }, 1200);
    });
  }

  // 用户 m00942 第 5 条：折叠柱子开关。柱子还是那些柱子，只是把「回复 / 没回 / 出错 /
  // 决策」这些日常柱子收起来，留下裁切、快照和实时——凌晨攒到缓冲上限那几刀才是要看的。
 var paneOpen = {window: [], rounds: [], decisions: []};
  // 图7：占比条与图例共用一份按 key 的配色，工具定义排最前也仍是橙色（s4），
  // 原本的系统蓝/历史紫/本轮绿/注入灰/动态青各自保持原色，不会整排错位。
  var RECORD_SEC_COLORS = {tool_definition: "s4", system: "s0", history: "s1", incoming: "s2", injection: "s3", dynamic: "s5"};
  function recordSecColorClass(sec, i){
    var key = sec && sec.key;
    return RECORD_SEC_COLORS[key] || ("s" + ((Number(i) || 0) % 6));
  }
 function payloadInfo(r){
    var known = typeof r.total_estimated_bytes === "number";
    var total = known ? r.total_estimated_bytes : (r.payload_bytes || 0);
    var toolInfo = typeof recordToolUsageInfo === "function" ? recordToolUsageInfo(r) : {recorded:false, bytes:0};
    var toolBytesKnown = toolInfo.recorded === true;
    if(toolBytesKnown) total = (Number(total) || 0) + toolInfo.bytes;
    var partial = known && r.payload_estimate_complete === false;
    // 体积只留一个口径（用户 m41511）：真正发出去的是图片 base64，源图大小是另一个数，
    // 摆在一起会让人以为「源比 base64 小」，所以不再显示。
    var note = known ? "文本/JSON " + fmtBytes(r.text_payload_bytes || 0) +
      " · 图片 " + (r.image_count || 0) + " 张 · base64 " + fmtBytes(r.image_base64_estimated_bytes || 0) +
      (partial ? " · " + (r.image_unknown_count || 0) + " 张源图缺失/大小未知" : "") : "旧记录文本JSON体积";
    note += toolBytesKnown ? " · 工具定义 " + fmtBytes(toolInfo.bytes) +
      (toolInfo.count !== null ? "（" + toolInfo.count + " 个）" : "") : " · 工具定义未记录";
    note += r.payload_measurement === "estimated_native_projection_not_wire_bytes"
      ? "；按框架原生图片请求投影预测，非实际wire抓包字节"
      : "；文本JSON、工具定义与显式图片估算，非网络实测字节";
    return {total: total, partial: partial, known: known, toolsKnown: toolBytesKnown, toolBytes: toolInfo.bytes, note: note,
      label: (partial ? "≥ " : "约 ") + fmtBytes(total)};
  }

  // 两页共用本页统计；0 是有效值，缺失值不冒充 0，推断与实测使用同一批记录。
  function recordPageStats(rows){
    // 独立子代理流程只供展开查看，派发与回传仍各算一次真实请求。
    rows = rows.filter(function(r){ return r.kind !== "subagent_flow" && r.outcome !== "subagent"; });
    var a = {count: rows.length, input: null, output: null, hit: null, estimate: null, delta: null,
      bytes: null, partial: false, hitCount: 0, estCount: 0, pairCount: 0};
    var hs = 0, hw = 0, es = 0, ew = 0, ds = 0, dw = 0;
    function number(v){
      if(v === null || v === undefined || v === "" || typeof v === "boolean") return null;
      var n = Number(v);
      return isFinite(n) && n >= 0 ? n : null;
    }
    function pct(v){ var n = number(v); return n !== null && n <= 100 ? n : null; }
    rows.forEach(function(r){
      var tk = r.tokens || {}, input = number(tk.input), output = number(tk.output);
      if(input !== null) a.input = (a.input === null ? 0 : a.input) + input;
      if(output !== null) a.output = (a.output === null ? 0 : a.output) + output;
      var ss = Array.isArray(r.step_stats) ? r.step_stats : [];
      var multi = Number(r.steps) > 1 && ss.length > 1;
      var hit = pct(tk.cache_hit), est = pct(r.hit_estimate);
      // 与表格单行保持一致：多步用逐步平均。
      if(multi){
        var se = pct(stepAvgPct(ss, "est"));
        if(se !== null) est = se;
      }
      // 用户 m05873：上游没回报缓存时不再拿反推值充数，这一轮不进命中平均（表格那格写「上游未报」）。
      if(r.hit_inferred || r.cache_unreported){
        hit = null;
      } else if(hit !== null && multi){
        var sh = pct(stepAvgPct(ss, "hit"));
        if(sh !== null) hit = sh;
      }
      var weight = input || 0;
      if(weight > 0){
        if(hit !== null){ hs += hit * weight; hw += weight; a.hitCount++; }
        if(est !== null){ es += est * weight; ew += weight; a.estCount++; }
        // 偏差保留“预估减命中”，只比较同一批、同时具备两个值的记录。
        if(hit !== null && est !== null){ ds += (est - hit) * weight; dw += weight; a.pairCount++; }
      }
      var p = payloadInfo(r), bytes = number(p.total);
      var bytesKnown = number(r.total_estimated_bytes) !== null || number(r.payload_bytes) !== null || p.toolsKnown === true;
      if(bytesKnown && bytes !== null) a.bytes = (a.bytes === null ? 0 : a.bytes) + bytes;
      if(!bytesKnown || !p.known || p.partial) a.partial = true;
    });
    if(hw) a.hit = hs / hw;
    if(ew) a.estimate = es / ew;
    if(dw) a.delta = ds / dw;
    return a;
  }

  function recordPageSummary(rows){
    var a = recordPageStats(rows);
    if(!a.count) return "";
    var hit = a.hit === null ? "—" : a.hit.toFixed(1) + "%";
    var est = a.estimate === null ? "—" : a.estimate.toFixed(1) + "%";
    var delta = a.delta === null ? "—" : a.delta.toFixed(1) + "pp";
    var size = a.bytes === null ? "请求体 —" : "请求体" + (a.partial ? "≥ " : "约 ") +
      (a.bytes === 0 ? "0 B" : fmtBytes(a.bytes).replace(/([KM])B$/, "$1"));
    // 用户 m14026 第 3 条：顺序跟表头一致——先「命中预估」再「缓存命中」。
    return "<span class='hint'>本页：入 " + tokText(a.input) + " · 出 " + tokText(a.output) +
      " · 预估 " + est + " · 命中 " + hit + " · 偏差 " + delta + " · " + size + "</span>";
  }

  // 决策记录与回复记录共用统计及分页布局。
  var ctxDecisions = [];
  var ctxDecisionsRequest = 0;
  var ctxDecisionsSid = "";
  var ctxDecisionsAt = 0;
  var ctxDecisionsError = "";
  // v3.94（用户 m08398）：展开过的那几行留节点。决策表以前每次轮询/切档都整表重建，
  // 刚点开的 ①②③④ 立刻被折回去（用户说的「上个模式切换又把折叠回去了」）。
  var ctxDecisionDetails = Object.create(null);
  // v3.97（用户 m09615 第 7 条）：展开过的详情留在内存里（键是 sid|快照名），切档、
  // 切页签再展开直接用缓存同步重画，不会先闪一下「加载中…」。
  var roundRecCache = Object.create(null);
  var ctxDecisionsInFlight = null;
