  (function(){
    try{
      var nav = (performance.getEntriesByType && performance.getEntriesByType("navigation")[0]) || null;
      var ntype = nav ? String(nav.type || "") : "";
      if(!ntype && performance.navigation){
        ntype = performance.navigation.type === 1 ? "reload" : "navigate";
      }
      // 用户 m30734：插件页在面板的 iframe 里，父页面按 F5 时 iframe 自己拿到的是
      // navigate（不是 reload），只看自己的导航类型就会退回第一页。父页面同源，
      // 顺手读一下它的导航类型，父页面是刷新/前进后退就一起算刷新。
      var ptype = "";
      try{
        var pnav = (window.parent && window.parent !== window && window.parent.performance)
          ? window.parent.performance.getEntriesByType("navigation")[0] : null;
        ptype = pnav ? String(pnav.type || "") : "";
      }catch(e2){ ptype = ""; }
      if(ntype === "reload" || ntype === "back_forward" ||
         ptype === "reload" || ptype === "back_forward"){
        var saved = sessionStorage.getItem("mdp_cur_page") || "";
        if(saved) curPage = saved;
      }
    }catch(e){}
  })();
  // 用户 m07864 第 1 条：头部说明文字统一走 setSub()，顺手记进 sessionStorage。
  // 再进这一页时脚本一开始就把上次的文案写回去，不会先闪「加载中…」再跳成长句。
  (function(){
    var t = "";
    try { t = sessionStorage.getItem(SET_SUB_KEY) || ""; } catch(e){ t = ""; }
    var el = document.getElementById("set-sub");
    if(el && t) el.textContent = t;
  })();
  function jevSavePages(){
    ++MC_JEV_EDIT;
    var clean = jevPages().map(function(pg){
      return {
        id: String(pg.id || "1"),
        name: String(pg.name || ""),
        protocol: jevPageProtocol(pg),
        base: String(pg.base || ""),
        model: String(pg.model || "")
      };
    });
    if(configCache) configCache["jev_apis"] = JSON.stringify(clean);
    dirty = true;
    saveNow();
  }
  function jevAddPage(){
    var pages = jevPages();
    if(pages.length >= 12){ alert("最多 12 页。"); return; }
    var id = jevNextPageId();
    pages.push({id: id, name: "", protocol: "systemone", base: "", model: "", api_key_set: false, api_key_masked: ""});
    JEV_PAGE = id;
    JEV_MODELS = [];
    JEV_MODEL_ERR = "";
    jevSavePages();
    jevRerenderCard();
  }
  function jevDelPage(){
    var pages = jevPages();
    if(pages.length <= 1) return;
    var dying = jevPage();
    var gone = String(dying.id || "1");
    // 页删了，它那份密钥也别留在插件数据目录里。
    if(dying.api_key_set) mdFetch(API + "/jev-key", {
      method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({api_key: "", id: gone})
    });
    JEV_APIS = pages.filter(function(pg){ return String(pg.id) !== gone; });
    JEV_PAGE = String(JEV_APIS[0].id || "1");
    // 先移除五个槽位中对该页的引用，再和接口清单一起提交同一份快照。
    var slots = mcSlots("jev");
    var keep = slots.filter(function(s){ return s.key !== "custom:" + gone; });
    if(keep.length !== slots.length) mcStore("jev", keep);
    jevSavePages();
    jevRerenderCard();
  }

  // 用户 m01978 第 3 条：点「填入API」那一行的名字改名。
  function jevRenamePage(){
    var pg = jevPage();
    if(!pg) return;
    mdPrompt({
      title: "给这个接口改名",
      message: "名字会显示在这一行的标签、模型下拉和页签悬浮上。",
      value: jevPageName(pg),
      placeholder: "填入API",
      ok: "保存"
    }).then(function(name){
      if(name === null || pg !== jevPage()) return;
      pg.name = String(name || "").trim().slice(0, 24);
      jevSavePages();
      jevRerenderCard();
      jevRefresh();
    });
  }

  function ppLayoutPath(s, light){
    return "/prompt-layout?kind=" + s.kind + "&sid=" + encodeURIComponent(s.sid) + (light ? "&light=1" : "") + "&_=" + Date.now();
  }

  function ppLoad(s, discard, warm, force){
    // 用户 m17221：勾子代理时保存和重拉可能撞上一条还没回来的旧布局请求；
    // 旧请求晚到会把新清单盖回去（锁定行消失、原生行还在）。force 时另起新请求，
    // 并让旧响应看到 seq 变化后直接丢弃。
    if(s.loading && !force) return s.loading;
    var edit = s.editSeq;
    s.error = ""; s.seq += 1;
    var seq = s.seq, finalTicket = ++ppPresetFinal.issued;
    // 带上时间戳：布局接口是按 kind+sid 取的，浏览器会拿旧的缓存盖上新的默认模板名（用户图1/图6）。
    // G1（v25）：编辑页首屏先拿轻量布局立刻开画；81KB 的完整 system 预览由 ppPreview 随后补上。
    var url = ppLayoutPath(s, true);
    s.loading = ppRequest(url).then(function(d){
      if(seq !== s.seq) return null;
      if(!d.layout || !d.default_layout || !Array.isArray(d.catalog)) throw new Error("提示词接口缺少模板或目录");
      ppAcceptPresetFinal(d, finalTicket);
      var replace = edit === s.editSeq && (!s.loaded || discard || !s.dirty);
      s.catalog = d.catalog; s.defaultLayout = ppClone(d.default_layout);
      ppAcceptSources(s, d);
      // 用户 m27871：摘要总开关没开时，模块行要显示成未启用（后端 payload 带 summary_on）。
      s.summary_on = d.summary_on !== false;
      s.toolChoices = Array.isArray(d.tool_choices) ? d.tool_choices : []; s.toolsSelected = Array.isArray(d.tools_selected) ? d.tools_selected.map(String) : [];
      // 本页的勾选与会话布局合并后的显示值分开，不能把群限制写成全局选择。
      s.subagentChoices = Array.isArray(d.subagent_choices) ? d.subagent_choices : [];
      s.subagentExcluded = Array.isArray(d.subagent_excluded) ? d.subagent_excluded.map(String) : [];
      s.subagentPageExcluded = Array.isArray(d.subagent_page_excluded) ? d.subagent_page_excluded.map(String) : s.subagentExcluded.slice();
      s.officialReference = d.official_reference || null; s.nativeTemplates = d.native_templates || null;
      s.formatCheck = d.format_check || null;
      s.pluginSegs = [];
      if(replace){
        s.layout = ppClone(d.layout); s.revision = d.revision; s.inherited = !!d.inherited;
        s.recommendationPending = false; s.restoreCandidates = [];
        s.defNotice = d.default_notice || null;
        ppAdoptSkeletons(s);
        // 用户第 ⑥ 条：布局换了以后，本机记的折叠 id 只认还在的那些，删掉的顺手清掉。
        ppFoldPrune(s);
        s.dirty = false; s.preview = d.preview || null; s.notice = "";
        ppSnapBase(s);
      }else if(d.revision !== s.revision){
        // 用户 m14457 图1：决策/回复两个 tab 各持一份 revision，另一边保存过之后，
        // 这边每勾一次「启用」都拿旧 revision 去存 → 409，磁盘没变，看着像「勾了没生效」。
        // revision 是整份 _data 的哈希，但保存只写自己这个 kind，所以跟进版本号不会覆盖别人。
        s.revision = d.revision;
        s.notice = "服务端版本已有变化；草稿未被覆盖，保存时将检查版本。";
      }
      s.loaded = true; s.loading = null; ppRenderEditor(s); ppPaintPreview(s);
      // 用户 m08755：JEV 页一打开就把真实实时窗取一次，测试才有内容可用。
      // 用户 m09506：决策 / 回复页的实时窗也要真实内容，三页都取。
      if(!s.rtFetched){ s.rtFetched = true; ppLoadWindowText(s).then(function(){ ppRenderEditor(s); ppPaintPreview(s); }); }
      if(s.referencesPending) return ppRefreshReferences(s);
      // 预热另一页只为填「＋ 新增」下拉，用不到预览，别为它重排一遍 system。
      if(warm) return null;
      // 服务端随布局一起给的预览就是这份布局的结果：补骨架 key 只改前端认模块用的 key，
      // 服务端装配文本模块时根本不读它（state/prompt_layout.py 归一化时把 text 的 key 清空），
      // 所以正文不会变，直接用它，不再为同一份布局重排一次。
      if(replace && s.preview && typeof s.preview.system === "string"){
        s.previewPending = false; ppPaintPreview(s); return s.preview;
      }
      return ppPreview(s);
    }).catch(function(err){
      // G1：切页签 / 离开页面触发的中止是预期行为——静默清掉加载态，不写错误。
      if(mdAbortIsAbort(err)){ if(seq === s.seq){ s.loading = null; s.previewPending = false; } return null; }
      if(seq !== s.seq) return null;
      s.loading = null; s.previewPending = false; s.error = "读取失败（草稿保留）：" + err.message; ppRenderEditor(s); ppPaintPreview(s);
      return s.referencesPending ? ppRefreshReferences(s) : null;
    });
    return s.loading;
  }
  function ppSave(s, inherit){
    if(!s.loaded || s.saving) return Promise.resolve(false);
    if(s.loading) return s.loading.then(function(){ return ppSave(s,inherit); });
    // 用户 m15486（G51）：保存前先把右侧改过的输出要求 / 输出格式转成自定义模板，
    // 再走原来的保存；转模板失败就不保存，草稿原样留着。
    if(inherit) return ppSaveNow(s, inherit);
    return ppPromoteDrafts(s).then(function(ok){ return ok ? ppSaveNow(s, inherit) : false; });
  }
  function ppSaveNow(s, inherit, additionAction){
    if(!s.loaded || s.saving) return Promise.resolve(false);
    // 2026-12-02：正在飞的「模块改名自动保存」先让它落盘并更新 s.revision，
    // 否则整份保存会用旧 revision 撞成 409 自冲突。
    if(s.labelSaving && s.labelSavePromise){
      return s.labelSavePromise.then(function(){ return ppSaveNow(s, inherit, additionAction); },
        function(){ return ppSaveNow(s, inherit, additionAction); });
    }
    // 用户 m09506：存之前再补一次 key——只在载入/ACK 后补的话，第一次保存仍然把空 key 写进服务端，
    // 下次打开又成了一条「同名但没接回模板」的记录。正文不动，只补 key。
    if(!inherit) ppAdoptSkeletons(s);
    var edit = s.editSeq, payload = {kind:s.kind,sid:s.sid,layout:inherit ? null : ppClone(s.layout),expected_revision:s.revision};
    if(additionAction) payload.addition_action = {id:additionAction.id, ignore:!!additionAction.ignore};
    // 这次整份保存已经带上 s.layout 里所有最新名字：撤掉还没发的改名定时器与队列，别重复提交。
    if(typeof ppCancelLabelTimers === "function") ppCancelLabelTimers(s);
    if(s.labelQueue) s.labelQueue = Object.create(null);
    var finalTicket = ++ppPresetFinal.issued;
    s.saving = true; s.error = ""; s.notice = ""; ppPaintStatus(s);
    return ppRequest("/prompt-layout",payload).then(function(d){
      if(!d.layout || !Array.isArray(d.catalog)) throw new Error("保存响应缺少已确认的模板");
      ppAcceptPresetFinal(d, finalTicket);
      // ACK this exact save only. Never replace a newer draft typed during the request.
      s.revision = d.revision; s.catalog = d.catalog;
      ppAcceptSources(s, d);
      s.summary_on = d.summary_on !== false;
      if(Array.isArray(d.tool_choices)) s.toolChoices = d.tool_choices;
      if(Array.isArray(d.tools_selected)) s.toolsSelected = d.tools_selected.map(String);
      if(Array.isArray(d.subagent_choices)) s.subagentChoices = d.subagent_choices;
      if(Array.isArray(d.subagent_excluded)) s.subagentExcluded = d.subagent_excluded.map(String);
      if(Array.isArray(d.subagent_page_excluded)) s.subagentPageExcluded = d.subagent_page_excluded.map(String);
      s.officialReference = d.official_reference || null; s.nativeTemplates = d.native_templates || null;
      s.formatCheck = d.format_check || null;
      if(d.default_layout) s.defaultLayout = ppClone(d.default_layout);
      s.inherited = !!d.inherited; s.saving = false;
      s.recommendationPending = false;
      if(d.default_notice) s.defNotice = d.default_notice;
      if(edit === s.editSeq){
        // 保存期间若刚好又改了模块名，先留住最新名字，别被旧回包盖回；下面 ppDrainLabelQueue 会立刻补存。
        var keepLabels = Object.create(null);
        var prevMods = (s.layout && s.layout.modules) || [];
        var hasPendingLabel = function(mid){
          return !!(mid && ((s.labelTimers && s.labelTimers[mid])
            || (s.labelQueue && Object.prototype.hasOwnProperty.call(s.labelQueue, mid))));
        };
        for(var li = 0; li < prevMods.length; li++){
          var pm = prevMods[li], pmid = pm ? String(pm.id || "") : "";
          if(pmid && hasPendingLabel(pmid)) keepLabels[pmid] = String(pm.label || "");
        }
        s.layout = ppClone(d.layout); ppAdoptSkeletons(s); s.dirty = false; s.preview = d.preview || s.preview;
        ppSnapBase(s);
        var nextMods = (s.layout && s.layout.modules) || [];
        for(var lj = 0; lj < nextMods.length; lj++){
          var nm = nextMods[lj], nmid = nm ? String(nm.id || "") : "";
          if(nmid && Object.prototype.hasOwnProperty.call(keepLabels, nmid)){
            nm.label = keepLabels[nmid];
          }
        }
        s.notice = inherit ? (s.kind === "reply" && !s.sid ? "已恢复默认，无需重载。" : "已恢复继承，无需重载。")
          : "已保存，无需重载。";
      }else{
        s.dirty = true; s.notice = "先前版本已保存；刚输入的新草稿仍未保存。";
      }
      ppRenderEditor(s); ppPaintPreview(s);
      if(s.referencesPending) ppRefreshReferences(s); else ppPreview(s);
      // 保存期间用户又改了模块名：保存完立刻补发那一次自动保存。
      if(typeof ppDrainLabelQueue === "function") ppDrainLabelQueue(s);
      return true;
    }).catch(function(err){
      s.saving = false;
      var conflict = err.status === 409 || /conflict/i.test(err.code || "");
      s.error = conflict ? "版本冲突：未覆盖服务端，草稿保留。请先复制需要的改动，再刷新页面重新读取。" : "保存失败（草稿保留）：" + err.message;
      ppPaintStatus(s);
      if(s.referencesPending) ppRefreshReferences(s);
      if(typeof ppDrainLabelQueue === "function") ppDrainLabelQueue(s);
      return false;
    });
  }
  // 用户 m05290 图3/图1（A52）：右栏「复制」拿预览里真正会注入的正文——
  // 工具段这类正文是预览时才拼出来的，左栏参考文本可能与实际不一致；找不到再退回参考文本。
  function ppModuleCopyText(s, module){
    if(!s || !module) return "";
    if(module.type === "dynamic" && module.content) return String(module.content);
    var parts = (s.preview && s.preview.parts) || [], id = String(module.id || "");
    for(var i = 0; i < parts.length; i++){
      if(id && String((parts[i] || {}).id || "") === id) return String((parts[i] || {}).text || "");
    }
    return ppReferenceText(s, module);
  }
  function ppMarkAddition(s, id){
    if(!Array.isArray(s.layout.managed_additions)) s.layout.managed_additions = [];
    var managed = s.layout.managed_additions;
    if(managed.indexOf(id) < 0) managed.push(id);
  }
  function ppApplyRecommendation(s, id, action){
    var fromCard = action !== "add";
    if(fromCard && (s.saving || s.loading)) return;
    var entry = ppAvailableRecommendations(s, !fromCard).find(function(r){ return r.module.id === id; });
    if(!entry) return;
    var saveNow = fromCard && !s.dirty && !entry.restore, ignore = action === "recommend-ignore";
    // 用户 m7468：恢复默认卡片处理过（加入或忽略）就从这次恢复候选里去掉；
    // 加回来/忽略都只改草稿，不单独保存，等用户点「保存全部改动」。
    if(entry.restore){
      s.restoreCandidates = (s.restoreCandidates || []).filter(function(r){
        return r && r.module && String(r.module.id) !== String(id);
      });
    }
    if(!ignore){
      var module = ppClone(entry.module);
      module.enabled = true;
      s.layout.modules.splice(ppRecommendationSlot(s, entry), 0, module);
    }
    ppMarkAddition(s, id);
    if(fromCard && !entry.restore) s.recommendationPending = true;
    ppChanged(s, true);
    // Only a clean starting layout can be snapshotted now without committing other edits.
    if(saveNow) return ppSaveNow(s, false, {id:id, ignore:ignore});
  }
  // 用户 m7468：「全部恢复默认」不再删掉自定义模块、也不立即保存；在草稿里按默认布局
  // 恢复默认模板的顺序和启用状态，缺的默认模块列成推荐卡，等用户点「添加并启用」。
  function ppRestoreDefaultsAction(s){
    if(!s || !s.loaded || s.saving || !s.layout) return;
    var res = ppRestoreDefaultsDraft(s);
    if(res.changed) ppChanged(s, true);
    else { ppRenderEditor(s); ppPaintPreview(s); }
    var text = res.changed ? "已恢复默认模板，自定义模块没动；改动还没保存，点「保存全部改动」才会生效。"
      : (res.missing ? "默认模块已恢复，自定义模块没动；改动还没保存，点「保存全部改动」才会生效。"
        : "当前已经是默认模板，无需恢复；自定义模块没动。");
    if(res.missing) text += "之前删掉的 " + res.missing + " 个默认模块在下面，点「添加并启用」才会回来。";
    s.notice = text;
    ppPaintStatus(s);
  }
  function ppToggleRecommendation(button, card){
    var body = card.querySelector("pre");
    body.hidden = !body.hidden;
    button.setAttribute("aria-expanded", String(!body.hidden));
    button.textContent = body.hidden ? "查看内容" : "收起内容";
  }
  function ppAddRegion(root, select){
    var option = select.options[select.selectedIndex];
    var fixed = option && option.getAttribute("data-pm-region");
    var state = ppState(root.getAttribute("data-pp-editor"));
    var region = fixed || state.zonePick || "system";
    root.querySelectorAll("[data-pm-zone-pick]").forEach(function(btn){
      btn.disabled = !!fixed;
      btn.classList.toggle("on", btn.getAttribute("data-pm-zone-pick") === region);
    });
    root.querySelector("select[data-pm-zone]").value = region;
  }
  function ppModuleAction(s, action, index, selected, zone){
    if(!s.loaded) return;
    var list = s.layout.modules, module = list[index];
    if(action === "recommend-add" || action === "recommend-ignore"){
      return ppApplyRecommendation(s, selected, action);
    }
    // 用户 m09986 第 8 条：折叠 / 展开一张卡——只是看的时候收起来，不动布局、不标脏。
    if(action === "fold"){
      s.collapsed = s.collapsed || {};
      var fid = String((module && module.id) || index);
      if(s.collapsed[fid]) delete s.collapsed[fid]; else s.collapsed[fid] = 1;
      // 用户第 ⑥ 条：折叠状态记进 localStorage，刷新页面还照旧收着。
      ppFoldSave(s);
      ppRenderEditor(s);
      return;
    }
    if(action === "add"){
      var pair;
      try{ pair = JSON.parse(selected || '["text",""]'); }catch(e){ return; }
      if(Array.isArray(pair) && pair[0] === "recommendation"){
        ppApplyRecommendation(s, pair[1], action); return;
      }
      // 用户 m28586 第 4 条：把本页自己的自定义模块再复制一份——照原样复制成一块文本，排在系统段末尾。
      if(Array.isArray(pair) && String(pair[0] || "") === "clone"){
        var spec = String(pair[1] || "").split("#");
        var cst = ppState(String(spec[0] || "")), cmod = null;
        if(cst && cst.layout && cst.layout.modules) cmod = cst.layout.modules[Number(spec[1] || -1)];
        if(!cmod || ppInjected(cst, cmod)) return;
        var cm = {id:"pm-" + Date.now().toString(36) + "-" + (++ppModuleCounter), type:"text", key:"",
                  label:String(cmod.label || "自写文本"), content:String(cmod.content || ""), enabled:true};
        var cat = list.length;
        for(var ci = 0; ci < list.length; ci++){
          var ct = String((list[ci] || {}).type || "");
          if(ct === "realtime_marker" || ct === "dynamic" || ct === "system_dynamic" ||
             (ct === "module" && (list[ci] || {}).location !== "system")){ cat = ci; break; }
        }
        list.splice(cat, 0, cm);
        ppChanged(s,true); return;
      }
      if(!Array.isArray(pair) || pair.length !== 2 || !ppTypeAllowed(s,pair[0])) return;
      if(ppInjected(s, {type:pair[0], key:pair[1]})) return;
      // 用户 m04617 图4：新增条上选了「加到动态段」，就建一块动态段（拼在聊天记录最后）。
      if(String(zone || "") === "dynamic"){
        module = {id:"pm-" + Date.now().toString(36) + "-" + (++ppModuleCounter), type:"dynamic", key:"",
                  label:"动态补充段", content:"", enabled:true};
        list.push(module); ppChanged(s,true); return;
      }
      module = {id:"pm-" + Date.now().toString(36) + "-" + (++ppModuleCounter),type:pair[0],key:String(pair[1] || ""),label:"自写文本",content:"",enabled:true};
      var ref = ppRef(s,module);
      // 用户 m01209 图2：小模块骨架点进来就把正文带上，不用自己从头写。
      if(ref && pair[0] === "text" && ref.skeleton && typeof ref.text === "string") module.content = ref.text;
      if(ref) module.label = String(ref.label || module.type);
      // 用户 m23323 图3：选「系统段」新增的模块落在「实时窗口」上面——系统段永远排在
      // 聊天记录之前，不能因为后加就跑到最底下去。动态段仍按原来的路径追加到最后。
      var at = list.length;
      for(var zi = 0; zi < list.length; zi++){
        var zt = String((list[zi] || {}).type || "");
        if(zt === "realtime_marker" || zt === "dynamic" || zt === "system_dynamic" ||
           (zt === "module" && (list[zi] || {}).location !== "system")){ at = zi; break; }
      }
      list.splice(at, 0, module);
    }else if(action === "remove" && module){
      // 用户 m02159 图3：人格 / 身份 / 实时窗口是固定段，只能放空或换人格，不能整段删掉。
      if(!ppCopyableModule(module, s)) return;
      if((s.recommendations || []).some(function(r){ return r.module.id === module.id; })) ppMarkAddition(s, module.id);
      list.splice(index,1);
      // 用户第 ⑥ 条：这一段没了，本机记的折叠状态里也别再留着它的 id。
      ppFoldPrune(s);
    }
    else if(action === "up" && module && index > 0){
      // 用户 m26048：动态段（强化格式遵守 / 记忆插件·本轮上下文）注入的是聊天记录末尾，
      // 不是系统提示词，所以只能在「实时窗口」下面挪，不能挪到它上面去。
      var upType = String(module.type || "");
      if((upType === "dynamic" || upType === "plugin_memory_ctx" || upType === "module")
         && String((list[index-1] || {}).type || "") === "realtime_marker") return;
      list.splice(index,1); list.splice(index-1,0,module);
    }
    else if(action === "down" && module && index < list.length-1){
      // 用户 m23323 图3：任何一段都不能越过「实时窗口」往下——越过就跑到聊天记录后面去了。
      if(String((list[index+1] || {}).type || "") === "realtime_marker") return;
      list.splice(index,1); list.splice(index+1,0,module);
    }
    else if(action === "dup" && module){
      // 用户 m27528 第 5 条：模块也能复制一份——副本排在原段后面，名字带「（副本）」后缀
      // （来源下拉里一眼认得出），正文照抄；动副本不碰原段。
      if(!ppCopyableModule(module, s)) return;
      var cp = {};
      Object.keys(module).forEach(function(k){ cp[k] = module[k]; });
      cp.id = "pm-" + Date.now().toString(36) + "-" + (++ppModuleCounter);
      cp.label = String(module.label || "这一段") + "（副本）";
      if(cp.type !== "text" && cp.type !== "custom"){ cp.type = "text"; cp.key = ""; cp.content = ppModuleCopyText(s, module); }
      list.splice(index + 1, 0, cp);
    }
    else if(action === "promote" && module){ ppPromote(s, index); return; }
    else if(action === "edit_tpl" && module && module.type === "custom"){
      // v4.84（用户 m09179 第 7 条）：模板库的编辑界面撤了，这个按钮改成跳到自定义页
      // 对应的那张卡上——正文就在那儿改，改完点「保存这一段」。
      ppTplSel[s.kind] = s.kind + "#" + index;
      ppSetPane("templates");
      setTimeout(function(){
        var card = document.querySelector("#pp-tpl [data-self-card='" + s.kind + "#" + index + "']");
        if(card && card.scrollIntoView) card.scrollIntoView({block:"center"});
        var ta = card ? card.querySelector("textarea") : null;
        if(ta && ta.focus) ta.focus();
      }, 80);
      return;
    }
    else if(action === "convert" && module && module.type !== "text"){
      if(!ppCanConvert(s,module)) return;
      module.content = ppReferenceText(s,module); module.type = "text"; module.key = "";
    }else return;
    ppChanged(s,true);
  }

  // ===== 用户 m01358：提示词左栏按住拖动换位（挤压让位 + 保存整份排序）=====
  // 交互只在 #settings 上委托一次：pointerdown 找行头，按住 220ms 或移动超过 6px
  // 才算进入拖动；拖动时原行离场、位置交给 .pm-drop-ph，ghost 跟着指针，其它行用
  // FLIP 过渡到新位置（挤压让位）；松手把新顺序写回 s.layout.modules 并走既有
  // ppChanged 脏标记，右上角「保存此排序」照旧整份提交。不碰 lib-1.js 与任何文案。
  var PM_DRAG = null;              // 当前拖动状态；null 表示没在拖
  var PM_DRAG_HOLD_MS = 220;       // 用户 m01358：按住这么久才算拖，避免误触
  var PM_DRAG_SLOP_PX = 6;         // 或者移动超过 6px 也直接进入拖动
  var PM_DRAG_FLIP_MS = 140;       // 挤压让位的过渡时长

  // 用户 m01358：实时窗口（realtime_marker）是布局分界线，任何段都不能跨到另一侧；
  // 它自己也不参与拖动。用户 m35627 图3：插件注入段只是不能编辑，位置可以动，
  // 只要不跨过实时窗口（ppReorderModules 的屏障负责）。
  function pmDragFixedModule(module){
    if(!module) return true;
    return String(module.type || "") === "realtime_marker";
  }
  // 纯函数：把 list[from] 挪到下标 to（to 表示「拿掉 from 之后重新插入的最终下标」）。
  // 用户 m01358：实时窗口是屏障，跨侧一律拒绝；它自己也不许动。拒绝时返回 null，
  // 成功时返回新数组，不改入参。
  // 用户 m9041 第 8 条（G26）把屏障口径写死成这三句；本次核对确认现有实现已经满足，逻辑没动：
  //   ① 实时窗口是分界线：它上面是本轮消息之前的系统提示词（身份 / 人格 / 系统段 / 工具说明），
  //      它下面是跟着聊天记录走的动态段（type=dynamic，以及 system_memory / system_time 时间段）；
  //   ② 动态段不能挪到实时窗上面，系统段不能挪到实时窗下面；
  //   ③ 实时窗自己不能被拖走。
  // 等价实现只有一条：任何一段跨过实时窗下标（from 与 to 分居 i 两侧）就返回 null；
  // 同侧换位与原地不动不受影响。屏障认的是位置本身、不是类型，所以不用再补 type 级判断，
  // 也就不会误伤已有的合法拖动。
  function ppReorderModules(list, from, to){
    if(!Array.isArray(list)) return null;
    var n = list.length;
    if(n < 1) return null;
    if(typeof from !== "number" || typeof to !== "number") return null;
    if(!isFinite(from) || !isFinite(to)) return null;
    if(Math.floor(from) !== from || Math.floor(to) !== to) return null;
    if(from < 0 || from >= n || to < 0 || to >= n) return null;
    for(var i = 0; i < n; i++){
      if(String((list[i] || {}).type || "") !== "realtime_marker") continue;
      if(from === i) return null;
      if(from < i && to >= i) return null;
      if(from > i && to <= i) return null;
    }
    var out = list.slice();
    out.splice(to, 0, out.splice(from, 1)[0]);
    return out;
  }

  // G5：整组（span 个连续模块）同口径重排——to 表示拿掉整组后重新插入的「首块最终下标」。
  // 参数非法、范围越界、范围自身包含 realtime_marker 或整组跨过实时窗屏障时返回 null。
  function ppReorderModuleRange(list, from, span, to){
    if(!Array.isArray(list)) return null;
    var n = list.length;
    if(n < 1) return null;
    if(typeof from !== "number" || typeof span !== "number" || typeof to !== "number") return null;
    if(!isFinite(from) || !isFinite(span) || !isFinite(to)) return null;
    if(Math.floor(from) !== from || Math.floor(span) !== span || Math.floor(to) !== to) return null;
    if(span < 1 || from < 0 || from + span > n) return null;
    if(to < 0 || to > n - span) return null;
    for(var i = 0; i < n; i++){
      if(String((list[i] || {}).type || "") !== "realtime_marker") continue;
      if(from <= i && i < from + span) return null;       // 实时窗本身不能被拖，也不能夹在组里
      if(from + span <= i){ if(to + span > i) return null; }  // 原来在屏障上方，落点仍须在屏障上方
      else if(from > i){ if(to <= i) return null; }            // 原来在屏障下方，落点仍须在屏障下方
    }
    var out = list.slice();
    var block = out.splice(from, span);
    Array.prototype.splice.apply(out, [to, 0].concat(block));
    return out;
  }
  function ppCanMoveModule(list, from, to){
    return ppReorderModules(list, from, to) !== null;
  }

  // 跨屏障时往回收：从指针算出来的落点朝原位置一步步退，退到第一个合法位置
  // （等价于「夹在同侧」），一步都不合法就回原位。合法性只问 ppReorderModules。
  // G5a：群组子项用「组内槽位」算目标，提交时再换算成扁平 list 下标（groupStart + slot）。
  function pmDragFlat(d, slot){
    return d && d.child ? (d.groupStart + slot) : slot;
  }
  function pmDragClampTarget(d, to){
    var list = d && d.state && d.state.layout ? d.state.layout.modules : null;
    var from = d ? d.from : 0, span = d && d.span ? d.span : 1;
    if(!Array.isArray(list) || from < 0 || from >= list.length) return from;
    var orig = d && d.child ? (from - d.groupStart) : from;
    var maxSlot = d && d.child ? (d.groupSpan - 1) : (list.length - span);
    if(to === orig) return orig;
    if(to < 0) to = 0;
    if(to > maxSlot) to = maxSlot;
    var step = to > orig ? -1 : 1;
    for(var t = to; t !== orig; t += step){
      if(ppReorderModuleRange(list, from, span, pmDragFlat(d, t)) !== null) return t;
    }
    return orig;
  }

  // 用户 m01358：index.html 里 .pm-module.pm-dragging 只写了 0.35 半透明（旧脚手架），
  // 半透明不腾位置，占位块会和原行叠成两行；这里补成 display:none，让占位块真正
  // 顶替原行。行头禁掉文字选择，免得按住时把标题选中。本轮只改 app.js，不动 index.html。
  function pmDragEnsureStyle(){
    if(document.getElementById("pm-drag-css")) return;
    var style = document.createElement("style");
    style.id = "pm-drag-css";
    style.textContent = ".pm-modules .pm-module-head{user-select:none;-webkit-user-select:none;}"
      + ".pm-module.pm-dragging{display:none;}";
    (document.head || document.documentElement).appendChild(style);
  }

  function bindPmModuleDrag(box){
    if(!box || box.__pmDragBound) return;
    box.__pmDragBound = true;
    pmDragEnsureStyle();
    box.addEventListener("pointerdown", pmDragDown);
    // 拖到一半又触发浏览器自带拖拽（图片/链接）会把 pointer 事件链打断，直接拦掉。
    box.addEventListener("dragstart", pmDragBlockNative);
  }

  function pmDragBlockNative(e){
    if(PM_DRAG && PM_DRAG.started && e.cancelable) e.preventDefault();
  }

  function pmDragDown(e){
    if(PM_DRAG || e.button !== 0 || !e.target || !e.target.closest) return;
    var t = e.target;
    var sec = t.closest("section.pm-module[data-pm-module]");
    if(!sec) return;
    // 用户 m06003 图3：实时窗是固定位置，不给拖动。
    if(sec.classList.contains("pm-realtime")) return;
    var head = t.closest(".pm-module-head");
    if(!head || head.closest("section.pm-module") !== sec) return;
    // G5b：勾选、来源下拉、行尾按钮这些交互元素照旧走自己的点击，不启动拖动。
    // 唯一放宽的是可改名输入框 input.pm-label：未聚焦时按住 220ms 或移动 >6px 起拖，
    // 轻点松手不移动则照常聚焦编辑；已聚焦（正在选字）时保持原生行为。
    var labelInput = t.closest ? t.closest("input.pm-label") : null;
    if(labelInput){
      if(document.activeElement === labelInput) return;
      if(e.cancelable) e.preventDefault();
    }else if(t.closest("input,select,button,label,textarea,a")) return;
    var root = sec.closest("[data-pp-editor]");
    // G5a：格式群组里的子项可在同一 .pm-format-items 内拖动排序（span=1，不跨组）。
    var isChild = sec.getAttribute("data-pm-format-child") === "1";
    var container, groupSec = null;
    if(isChild){
      var itemsBox = sec.parentElement && sec.parentElement.classList && sec.parentElement.classList.contains("pm-format-items") ? sec.parentElement : null;
      groupSec = itemsBox && itemsBox.parentElement && itemsBox.parentElement.classList && itemsBox.parentElement.classList.contains("pm-format-group") ? itemsBox.parentElement : null;
      if(!itemsBox || !groupSec) return;
      container = itemsBox;
    }else{
      // 用户 m01358：新版左栏的行直接铺在编辑卡里，没有 .pm-modules 包裹层，取不到就用编辑器本身当容器。
      container = sec.closest(".pm-modules") || root;
    }
    if(!container || !root) return;
    var kind = root.getAttribute("data-pp-editor");
    var s = ppState(kind);
    var list = s && s.layout ? s.layout.modules : null;
    // 保存/加载期间界面马上会重画，这时不接拖动，免得拖到一半行被换掉。
    if(!s || !s.loaded || s.saving || s.loading || !Array.isArray(list) || list.length < 2) return;
    var from = Number(sec.getAttribute("data-pm-module"));
    if(Math.floor(from) !== from || from < 0 || from >= list.length) return;
    var span = isChild ? 1 : Math.max(1, Number(sec.getAttribute("data-pm-span")) || 1);
    if(span < 1 || from + span > list.length) return;
    var groupStart = -1, groupSpan = 0;
    if(isChild){
      groupStart = Number(groupSec.getAttribute("data-pm-module"));
      groupSpan = Number(groupSec.getAttribute("data-pm-span")) || 0;
      if(Math.floor(groupStart) !== groupStart || groupStart < 0 || groupSpan < 2 ||
         from < groupStart || from >= groupStart + groupSpan) return;
    }
    for(var fi = from; fi < from + span; fi++){ if(pmDragFixedModule(list[fi])) return; }
    var origSlot = isChild ? (from - groupStart) : from;
    PM_DRAG = {
      kind: kind, state: s, from: from, span: span, sec: sec, head: head,
      child: isChild, groupSec: groupSec, groupStart: groupStart, groupSpan: groupSpan, origSlot: origSlot,
      labelInput: labelInput || null, labelClickX: e.clientX, labelClickY: e.clientY,
      container: container, root: root, rows: [], gap: 0, at: origSlot,
      ghost: null, ph: null, offsetY: 0, pointerId: e.pointerId,
      startX: e.clientX, startY: e.clientY, lastY: e.clientY,
      started: false, timer: 0
    };
    PM_DRAG.timer = setTimeout(pmDragHold, PM_DRAG_HOLD_MS);
    document.addEventListener("pointermove", pmDragMove, true);
    document.addEventListener("pointerup", pmDragUp, true);
    document.addEventListener("pointercancel", pmDragCancel, true);
    document.addEventListener("keydown", pmDragKeyDown, true);
    // 用户 m01358：blur 不能带捕获，否则行内任意控件失焦都会被当成窗口失焦，拖动刚按下就被取消。
    window.addEventListener("blur", function(ev){ if(ev.target === window) pmDragCancel(); });
  }

  function pmDragHold(){
    if(!PM_DRAG || PM_DRAG.started) return;
    PM_DRAG.timer = 0;
    pmDragStart();
  }

  function pmDragStart(){
    var d = PM_DRAG;
    if(!d || d.started) return;
    if(d.timer){ clearTimeout(d.timer); d.timer = 0; }
    if(!document.body.contains(d.sec) || !document.body.contains(d.container) || d.sec.parentNode !== d.container){
      pmDragCleanup();
      return;
    }
    var rect = d.sec.getBoundingClientRect();
    if(rect.height < 2 || rect.width < 2){ pmDragCleanup(); return; }
    d.offsetY = Math.max(0, Math.min(rect.height, d.startY - rect.top));
    // 用户 m01358：原位置插同高占位块，原行加 pm-dragging 离场，位置交给占位块。
    var ph = document.createElement("div");
    ph.className = "pm-drop-ph";
    ph.style.boxSizing = "border-box";
    ph.style.height = Math.round(rect.height) + "px";
    d.container.insertBefore(ph, d.sec);
    d.ph = ph;
    // ghost 是行克隆：fixed 跟随指针，宽高/左边取原行 rect，避免换行或跳动。
    var ghost = d.sec.cloneNode(true);
    ghost.classList.add("pm-drag-ghost");
    ghost.removeAttribute("data-pm-module");
    ghost.setAttribute("aria-hidden", "true");
    var ids = ghost.querySelectorAll("[id]");
    for(var i = 0; i < ids.length; i++) ids[i].removeAttribute("id");
    var focusables = ghost.querySelectorAll("input,select,button,textarea,a");
    for(var j = 0; j < focusables.length; j++) focusables[j].setAttribute("tabindex", "-1");
    ghost.style.boxSizing = "border-box";
    ghost.style.left = Math.round(rect.left) + "px";
    ghost.style.top = Math.round(rect.top) + "px";
    ghost.style.width = Math.round(rect.width) + "px";
    ghost.style.height = Math.round(rect.height) + "px";
    ghost.style.margin = "0";
    document.body.appendChild(ghost);
    d.ghost = ghost;
    d.sec.classList.add("pm-dragging");
    var cs = window.getComputedStyle(d.container);
    d.gap = parseFloat(cs.rowGap || cs.gap || "0") || 0;
    d.rows = pmDragRows(d);
    d.at = pmDragSlot(d);
    document.body.classList.add("pm-drag-body");
    d.container.classList.add("pm-drag-on");
    d.started = true;
    pmDragGhostTo(d, d.lastY);
    pmDragPlace(d, pmDragClampTarget(d, pmDragTargetIndex(d, d.lastY)));
  }

  // 去掉被拖行之后的顺序；占位块不算行。目标下标就是在这串里的插入槽位。
  function pmDragRows(d){
    var out = [], kids = d.container.children;
    for(var i = 0; i < kids.length; i++){
      var el = kids[i];
      if(el === d.sec || el === d.ph) continue;
      if(el.nodeType === 1 && el.classList && el.classList.contains("pm-module")) out.push(el);
    }
    return out;
  }

  // 占位块前面有几行（0..rows.length），也就是它当前的插入槽位。
  function pmDragSlot(d){
    var slot = d.rows.length;
    for(var i = 0; i < d.rows.length; i++){
      if(d.ph.compareDocumentPosition(d.rows[i]) & 4){ slot = i; break; }
    }
    return slot;
  }

  // 用户 m01358：按各 section 的中点算目标槽位，不每帧重建 DOM。
  // 探针取 ghost 的顶边（clientY - offsetY）：它代表这一段会落下的位置，所以按在
  // 行头任意高度都不会一按住就跳槽。offsetTop 不受 FLIP 的 transform 影响，也相对
  // 布局，滚动时照样准；占位块在某行前面时，那一行及后面的行要先减掉「占位块高度
  // + 一个 gap」再取中点。
  function pmDragTargetIndex(d, clientY){
    var rows = d.rows, n = rows.length;
    if(!n) return 0;
    var cTop = d.container.offsetTop;
    var probeY = clientY - d.offsetY - d.container.getBoundingClientRect().top;
    var slot = pmDragSlot(d);
    var phH = d.ph ? d.ph.offsetHeight : 0;
    for(var i = 0; i < n; i++){
      var top = rows[i].offsetTop - cTop - (i >= slot ? (phH + d.gap) : 0);
      var mid = top + rows[i].offsetHeight / 2;
      if(probeY < mid) return i;
    }
    return n;
  }

  // 占位块落位 + FLIP：先量当前视觉位置（可能还在上一段过渡里），清掉过渡，
  // 再挪占位块，量一次新位置，给每行反向位移后强制回流，最后过渡回 0。
  function pmDragPlace(d, to){
    if(!d || !d.started || to === d.at) return;
    var rows = d.rows, i;
    var before = [];
    for(i = 0; i < rows.length; i++) before.push(rows[i].getBoundingClientRect().top);
    for(i = 0; i < rows.length; i++){
      rows[i].style.transition = "none";
      rows[i].style.transform = "";
    }
    if(to >= rows.length) d.container.appendChild(d.ph);
    else d.container.insertBefore(d.ph, rows[to]);
    d.at = to;
    var after = [];
    for(i = 0; i < rows.length; i++) after.push(rows[i].getBoundingClientRect().top);
    var moved = false;
    for(i = 0; i < rows.length; i++){
      var dy = before[i] - after[i];
      if(Math.abs(dy) < 0.5){ rows[i].style.transform = ""; continue; }
      rows[i].style.transform = "translateY(" + dy + "px)";
      moved = true;
    }
    if(!moved) return;
    var reflow = d.container.offsetHeight;   // 强制回流：反向位移先落到布局上
    for(i = 0; i < rows.length; i++){
      if(!rows[i].style.transform) continue;
      rows[i].style.transition = "transform " + PM_DRAG_FLIP_MS + "ms cubic-bezier(.2,.8,.2,1)";
      rows[i].style.transform = "translateY(0)";
    }
  }

  function pmDragGhostTo(d, clientY){
    if(!d || !d.ghost) return;
    d.ghost.style.top = Math.round(clientY - d.offsetY) + "px";
  }

  function pmDragMove(e){
    var d = PM_DRAG;
    if(!d) return;
    if(e.pointerId !== undefined && e.pointerId !== d.pointerId) return;
    if(!d.started){
      if(e.buttons === 0){ pmDragCleanup(); return; }
      var dx = e.clientX - d.startX, dy = e.clientY - d.startY;
      if(dx * dx + dy * dy <= PM_DRAG_SLOP_PX * PM_DRAG_SLOP_PX) return;
      pmDragStart();
      d = PM_DRAG;
      if(!d || !d.started) return;
    }
    if(!document.body.contains(d.sec) || !document.body.contains(d.container)){ pmDragCancel(); return; }
    // 拖到窗口外松手时可能收不到 pointerup，回到页面后的第一次移动就地收尾。
    if(e.buttons === 0){ pmDragUp(e); return; }
    d.lastY = e.clientY;
    pmDragGhostTo(d, e.clientY);
    pmDragPlace(d, pmDragClampTarget(d, pmDragTargetIndex(d, e.clientY)));
    if(e.cancelable) e.preventDefault();
  }

  function pmDragUp(e){
    var d = PM_DRAG;
    if(!d) return;
    if(e.pointerId !== undefined && e.pointerId !== d.pointerId) return;
    if(!d.started){
      var lab = d.labelInput, lx = d.labelClickX, ly = d.labelClickY;
      pmDragCleanup();
      pmDragFocusLabel(lab, lx, ly);
      return;
    }
    d.lastY = e.clientY;
    var raw = pmDragTargetIndex(d, e.clientY);
    var to = pmDragClampTarget(d, raw);
    // 用户 m03817：跨实时窗的拖动整次作废。不能让占位块夹到最近合法位后
    // 松手还偷偷改同一侧的顺序——验收要求「拖到线上方/线下方被拒，顺序不变」。
    if(raw !== to && ppReorderModuleRange(d.state.layout.modules, d.from, d.span || 1, pmDragFlat(d, raw)) === null) to = d.origSlot;
    pmDragCommit(d, to);
  }

  // 松手：位置变了才重排 s.layout.modules，然后走 ppChanged(s,true) 的既有脏标记
  // 与重画/预览链路；位置没变就只把界面恢复原样，不弄脏。
  function pmDragCommit(d, to){
    var s = d.state, sec = d.sec, container = d.container, rows = d.rows, from = d.from, span = d.span || 1;
    var child = !!d.child, groupStart = d.groupStart || 0, groupSpan = d.groupSpan || 0;
    var oldGroupKey = child && d.groupSec ? String(d.groupSec.getAttribute("data-pm-format-key") || "") : "";
    var flatTo = pmDragFlat(d, to);
    // G5a：子项只在自己群组的区间内换算成扁平下标后再重排；组内先后变了但组还占原区间，
    // 不跨实时窗、不把群组分拆。
    var next = (flatTo !== from) ? ppReorderModuleRange(s.layout.modules, from, span, flatTo) : null;
    pmDragCleanup();
    pmDragSuppressClick();
    if(!next || !document.body.contains(sec) || !document.body.contains(container)) return;
    // rows 是去掉被拖段之后的顺序，插到 rows[to] 前面就落在 on 松手时的目标槽位；
    // to 等于 rows.length 表示放到末尾。
    container.insertBefore(sec, rows[to] || null);
    pmDragRenumber(container, child ? groupStart : 0);
    s.layout.modules = next;
    if(child && oldGroupKey && s.formatGroupOpen && s.formatGroupOpen[oldGroupKey]){
      // 组 key 由成员 id 顺序算出来，重排后换了 key；把展开状态迁到新 key，别一松手就合上。
      var newKey = typeof ppFormatGroupKey === "function" ? ppFormatGroupKey(s.layout.modules, groupStart, groupSpan) : "";
      if(newKey && newKey !== oldGroupKey){
        s.formatGroupOpen[newKey] = 1;
        delete s.formatGroupOpen[oldGroupKey];
      }
    }
    ppChanged(s, true);
  }

  // G5b：未聚焦的可改名输入框上「轻点松手」→ 照常聚焦编辑（pointerdown 已被 preventDefault，
  // 这里手动补一次 focus 并按点击位置放光标；拖起来了则不会走到这）。
  function pmDragFocusLabel(input, x, y){
    if(!input || !input.focus || !document.body.contains(input)) return;
    try{
      input.focus();
      if(typeof x === "number" && document.caretRangeFromPoint && input.setSelectionRange){
        var rg = document.caretRangeFromPoint(x, y);
        if(rg){
          var off = Math.max(0, Math.min(String(input.value || "").length, rg.startOffset || 0));
          input.setSelectionRange(off, off);
        }
      }
    }catch(e){}
  }

  // 用户 m01358：重排后把 data-pm-module 与序号文字一起刷新，保持既有选择器可用。
  function pmDragRenumber(container, base){
    var n = Math.max(0, Number(base) || 0), kids = container.children;
    for(var i = 0; i < kids.length; i++){
      var el = kids[i];
      if(el.nodeType !== 1 || !el.classList || !el.classList.contains("pm-module")) continue;
      var span = Math.max(1, Number(el.getAttribute("data-pm-span")) || 1);
      el.setAttribute("data-pm-module", String(n));
      var idx = el.querySelector(".pm-idx");
      // 用户 m05290（A56）：编号里带握把标记时只改 .pm-num，别把 ⠿ 抹掉。
      var num = idx ? idx.querySelector(".pm-num") : null;
      if(span > 1){
        // G5：折叠组占 span 个原始槽位；组头显示连续范围，子项沿用原始扁平下标顺延。
        if(num) num.textContent = (span === 1 ? String(n + 1) : (n + 1) + "\u2013" + (n + span));
        var childRows = el.querySelectorAll(".pm-format-items > section.pm-module[data-pm-format-child='1']");
        for(var c = 0; c < childRows.length; c++) childRows[c].setAttribute("data-pm-module", String(n + c));
        n += span;
        continue;
      }
      if(num) num.textContent = String(n + 1);
      else if(idx) idx.textContent = String(n + 1);
      n++;
    }
  }

  // 松手后浏览器还会补一个 click（落在行头或按钮上），一次性拦掉；没有 click 就
  // 400ms 后自己摘监听，不影响下一次正常点击。
  function pmDragSuppressClick(){
    var fired = false, timer = 0;
    function stop(ev){
      if(!fired){ fired = true; ev.preventDefault(); ev.stopPropagation(); }
      remove();
    }
    function remove(){
      window.removeEventListener("click", stop, true);
      if(timer){ clearTimeout(timer); timer = 0; }
    }
    window.addEventListener("click", stop, true);
    timer = setTimeout(remove, 400);
  }

  function pmDragKeyDown(e){
    if(!PM_DRAG) return;
    if(e.key === "Escape" || e.keyCode === 27){
      if(e.cancelable) e.preventDefault();
      pmDragCancel();
    }
  }

  function pmDragCancel(){
    if(!PM_DRAG) return;
    pmDragCleanup();
  }

  // 清理顺序：先摘监听与 ghost/占位块，再动状态，最后才让调用方去 ppChanged 重画。
  function pmDragCleanup(){
    var d = PM_DRAG;
    if(!d) return;
    PM_DRAG = null;
    if(d.timer){ clearTimeout(d.timer); d.timer = 0; }
    document.removeEventListener("pointermove", pmDragMove, true);
    document.removeEventListener("pointerup", pmDragUp, true);
    document.removeEventListener("pointercancel", pmDragCancel, true);
    document.removeEventListener("keydown", pmDragKeyDown, true);
    window.removeEventListener("blur", pmDragCancel, true);
    if(d.ghost && d.ghost.parentNode) d.ghost.parentNode.removeChild(d.ghost);
    if(d.ph && d.ph.parentNode) d.ph.parentNode.removeChild(d.ph);
    if(d.sec) d.sec.classList.remove("pm-dragging");
    if(d.container) d.container.classList.remove("pm-drag-on");
    if(document.body) document.body.classList.remove("pm-drag-body");
    var rows = d.rows || [];
    for(var i = 0; i < rows.length; i++){
      rows[i].style.transition = "";
      rows[i].style.transform = "";
    }
    d.ghost = null; d.ph = null; d.rows = [];
  }
  // ===== 用户 m9041 第 5、7 条：左栏点一行 → 右栏跳到对应块；工具清单点一下展开 =====
  // 左栏行是 section.pm-module[data-pm-module="下标"]，右栏预览在同一个 .pp-pane 里的
  // .pp-blocks 里，每块 .pp-blk。滚动只改 .pp-blocks 自己的 scrollTop（按 getBoundingClientRect
  // 的差值算），不用 scrollIntoView，免得整个设置页跟着跳。
  var PP_FOCUS_PAD = 8;        // 用户 m9041 第 5 条：目标块顶部留 8px 空隙
  var PP_FOCUS_MS = 1200;      // 高亮闪一下的时长，过后自动摘掉

  // 纯函数：给定右栏预览块和左栏行下标，选出该滚过去的那一块，返回它的位置；-1 表示没有块。
  // blocks 形如 [{midx:Number|null, idx:Number}]：midx 是新口径（块对应左栏里的模块下标），
  // idx 是旧口径（块在预览里的序号）。选择口径：
  //   ① 先精确找 midx === 下标；
  //   ② 有 midx 时找不到（比如这一段被停用了、预览里没有它）就取第一个 midx >= 下标的；
  //   ③ 一块都没有 midx（预览还没拿到新属性）时退回 idx；
  //   ④ 再不行就最后一块——宁可滚到最后，也别一动不动。
  function ppFocusBlockIndex(blocks, idx){
    var i, n = blocks ? blocks.length : 0;
    if(!n) return -1;
    var hasMidx = false;
    for(i = 0; i < n; i++){ if(blocks[i] && blocks[i].midx != null) hasMidx = true; }
    if(hasMidx){
      for(i = 0; i < n; i++){ if(blocks[i].midx === idx) return i; }
      for(i = 0; i < n; i++){ if(blocks[i].midx != null && blocks[i].midx >= idx) return i; }
      return n - 1;
    }
    for(i = 0; i < n; i++){ if(blocks[i] && blocks[i].idx === idx) return i; }
    return n - 1;
  }

  // 行所在的子页签里那份预览块容器；行在隐藏页签时取不到，就返回 null。
  function ppFocusBlocksOf(sec){
    if(!sec || !sec.closest) return null;
    var pane = sec.closest(".pp-pane:not([hidden])") || sec.closest(".pp-pane");
    return pane ? pane.querySelector(".pp-blocks") : null;
  }

  // 把 .pp-blk 上的两个下标读成纯函数要的结构；属性缺失记 null，别当成 0。
  function ppFocusBlockMeta(box){
    var out = [], list = box ? box.querySelectorAll(".pp-blk") : [];
    for(var i = 0; i < list.length; i++){
      var mi = list[i].getAttribute("data-ppb-midx");
      var bi = list[i].getAttribute("data-ppb-idx");
      out.push({ el:list[i],
                 midx:(mi === null || mi === "") ? null : Number(mi),
                 idx:(bi === null || bi === "") ? null : Number(bi) });
    }
    return out;
  }

  // 用户 m9041 第 5 条：高亮本体（.pp-blk.is-focus 的描边发光）由 index.html:3027 提供，
  // 这里只在页面里确实找不到那条规则时才补一份同样的兜底——两份同选择器写不同值会互相覆盖。
  // 只认「有没有一条选择器含 .pp-blk.is-focus 的规则」，不比对具体数值，样式仍归 index.html 管。
  function ppFocusEnsureStyle(){
    if(document.getElementById("pp-focus-css")) return;
    var has = false;
    try{
      var sheets = document.styleSheets || [];
      for(var i = 0; i < sheets.length && !has; i++){
        var rules = sheets[i].cssRules || [];
        for(var j = 0; j < rules.length; j++){
          if(String(rules[j].selectorText || "").indexOf(".pp-blk.is-focus") >= 0){ has = true; break; }
        }
      }
    }catch(err){ has = false; }
    if(has) return;
    var style = document.createElement("style");
    style.id = "pp-focus-css";
    style.textContent = ".pp-blk.is-focus{box-shadow:0 0 0 2px rgba(79,124,255,.55),0 0 18px rgba(79,124,255,.18);}";
    (document.head || document.documentElement).appendChild(style);
  }

  // 只滚预览框：块顶部对齐容器顶部再留 8px，并夹在 0..最大可滚距离之间。
  function ppFocusScroll(box, blk){
    if(!box || !blk) return;
    var cr = box.getBoundingClientRect();
    var br = blk.getBoundingClientRect();
    var top = box.scrollTop + (br.top - cr.top) - PP_FOCUS_PAD;
    var max = box.scrollHeight - box.clientHeight;
    if(max < 0) max = 0;
    if(top < 0) top = 0;
    if(top > max) top = max;
    if(Math.abs(top - box.scrollTop) >= 1) box.scrollTop = top;
  }

  // 闪一下：先摘掉同一容器里上一块的高亮，再给这一块加上，1.2 秒后自动摘。
  function ppFocusFlash(box, blk){
    if(!box || !blk || !blk.classList) return;
    var old = box.querySelectorAll(".pp-blk.is-focus");
    for(var i = 0; i < old.length; i++) old[i].classList.remove("is-focus");
    if(box.__ppFocusTimer){ clearTimeout(box.__ppFocusTimer); box.__ppFocusTimer = 0; }
    blk.classList.add("is-focus");
    box.__ppFocusTimer = setTimeout(function(){
      box.__ppFocusTimer = 0;
      if(blk.classList) blk.classList.remove("is-focus");
    }, PP_FOCUS_MS);
  }

  function ppFocusModuleRow(sec){
    var idx = Number(sec.getAttribute("data-pm-module"));
    if(!isFinite(idx) || idx < 0) return false;
    // G5：点折叠组头时定位到组内第一张「已启用且非 providerOff」的右栏卡片；
    // 展开后点子项仍由子项自己的 data-pm-module 精确定位。
    if(sec.classList && sec.classList.contains("pm-format-group")){
      var grpRoot = sec.closest ? sec.closest("[data-pp-editor]") : null;
      var grpState = grpRoot ? ppState(grpRoot.getAttribute("data-pp-editor")) : null;
      var grpList = grpState && grpState.layout ? grpState.layout.modules : null;
      var grpSpan = Math.max(1, Number(sec.getAttribute("data-pm-span")) || 1);
      var grpTarget = -1;
      if(Array.isArray(grpList)){
        for(var gi = idx; gi < idx + grpSpan && gi < grpList.length; gi++){
          if(ppModuleEnabled(grpState, grpList[gi]) && !ppProviderOff(grpState, grpList[gi])){ grpTarget = gi; break; }
        }
      }
      if(grpTarget < 0) return false;
      idx = grpTarget;
    }
    var box = ppFocusBlocksOf(sec);
    if(!box) return false;
    var metas = ppFocusBlockMeta(box), at = ppFocusBlockIndex(metas, idx);
    if(at < 0 || !metas[at]) return false;
    // 用户 m14129 第 2 条：点到收起的块先展开，再滚过去闪一下，不然只能看到一个标题。
    if(typeof ppPrevUnfold === "function") ppPrevUnfold(metas[at].el);
    ppFocusEnsureStyle();
    ppFocusScroll(box, metas[at].el);
    ppFocusFlash(box, metas[at].el);
    return true;
  }

  // Inline subagent panels remain separate from the tool definition tab.
  function ppToggleToolsPanel(tg){
    if(!tg || !tg.closest) return false;
    var sec = tg.closest("section.pm-module");
    var panel = sec ? sec.querySelector(".pm-tools-panel") : null;
    if(!panel) return false;
    var open = !!panel.hidden;
    panel.hidden = !open;
    var row = tg.closest(".pm-module-head") || tg.closest(".pm-tools-row") || null;
    if(row && row.classList) row.classList.toggle("pm-tools-open", open);
    if(sec.classList) sec.classList.toggle("pm-tools-open", open);
    return true;
  }

  function ppRefreshReferences(s){
    // A successful ordinary save may land during a module GET/save. Refresh once
    // after that request settles, never race its catalog/revision ACK.
    if(s.saving || s.loading){ s.referencesPending = true; return; }
    s.referencesPending = false;
    var error = s.error, edit = s.editSeq, refresh = ppLoad(s,false);
    // Automatic catalog refresh must not erase a failed save/conflict message.
    if(error){ s.error = error; ppPaintStatus(s); }
    return refresh.then(function(value){
      if(error && edit === s.editSeq && s.error !== error){ s.error = error + (s.error ? " · " + s.error : ""); ppPaintStatus(s); }
      return value;
    });
  }
  function ppReferencesSaved(sid, epoch){
    // 用户 m22158：改「Agent循环数 / 单轮工具上限」这类数字不走工具勾选那条路，
    // 以前只有勾工具（PP_REF_DIRTY 自增）才会重排预览，数字改了右边一直显示旧值。
    // 现在配置一存完就让当前这一页的预览按新值重排一次。
    if(!epoch){
      if(ppIsPromptPage(curPage) && ppPane !== "templates" && ppPane !== "tools"){
        var cur = ppState(ppPane);
        if(cur && cur.loaded) ppPreview(cur);
      }
      return;
    }
    if(PP_REF_DIRTY[sid] === epoch) delete PP_REF_DIRTY[sid];
    loadDecisionOptions();
    loadJevOptions();
    Object.keys(PP_STATES).forEach(function(k){
      var s = PP_STATES[k];
      // Global persona/tools can be inherited by any cached scope. Dirty states
      // still keep their original draft/revision in ppLoad.
      if((sid === "" || s.sid === sid) && s.loaded) ppRefreshReferences(s);
    });
  }
  function ppEnsureTplStates(){
    ["decision", "reply", "jev"].forEach(function(k){
      var st = ppState(k);
      if(!st || st.loaded || st.loading) return;
      ppLoad(st, false).then(function(){ if(ppPane === "templates") ppTplRender(); }, function(){});
    });
  }
  function ppSetPane(name){
    var nextPane = ppPaneName(name);
    // G1：切子页签先中止上一页签还在飞的读请求（/prompt-layout、/prompt-preview），
    // 别让旧请求继续占着后端串行队列，也别让旧回包写回新页签。
    if(nextPane !== ppPane) mdAbortScope("pane");
    ppPane = nextPane;
    // 用户 m14129 第 3 条：只记在本标签页，刷新回到同一子页签。
    try{ sessionStorage.setItem(PP_PANE_KEY, ppPane); }catch(e){}
    Array.prototype.forEach.call(document.querySelectorAll("#settings .pp-tab"),function(b){ b.classList.toggle("on",b.getAttribute("data-pp") === ppPane); });
    Array.prototype.forEach.call(document.querySelectorAll("#settings .pp-pane"),function(p){ p.hidden = p.getAttribute("data-pane") !== ppPane; });
    // 用户 m3096：模型卡跟着子页签走，切过来才量得到标签列宽（隐藏时量出来是 0）。
    ppSyncPairLabel();
    if(typeof ppEnsureTestModals === "function") ppEnsureTestModals();
    if(ppPane === "templates"){ ppEnsureTplStates(); ppTplRender(); return; }
    // G7c：切 kind 时先从 localStorage 恢复该页试跑结果（不弹窗），再异步对齐后端。
    if(typeof ppTestRestore === "function") ppTestRestore(ppPane);
    return ppAutoPreview();
  }
  // 用户 m16307 图1：pair2 那行的标签列要跟网格第一列一样宽，开关才跟上面的下拉左边缘对齐。
  // 第一列是 max-content（决策卡最长标签 5 字、回复卡 4 字，两张卡宽度不一样），所以量出来写进 --dlbw。
  function ppWarmOther(kind){
    // 用户 m06706：JEV 页的自定义模块也要能被另外两页的下拉读到，所以它去预热决策那页。
    var st = ppState(kind === "decision" ? "reply" : "decision");
    if(!st || st.loaded || st.loading) return;
    ppLoad(st, false, true).then(function(){ if(ppIsPromptPage(curPage) && ppPane === kind) ppRenderEditor(ppState(kind)); }, function(){});
  }
  // 用户 m04756：预热另一页会跟首屏的实时窗 / 预览抢服务端，等这一页画完再补。
  var ppWarmTimer = 0;
  function ppWarmLater(kind){
    if(ppWarmTimer) clearTimeout(ppWarmTimer);
    ppWarmTimer = setTimeout(function(){ ppWarmTimer = 0; ppWarmOther(kind); }, 900);
  }
  function ppAutoPreview(){
    if(!ppIsPromptPage(curPage)) return;
    ppLayout();
    if(ppPane === "templates"){ ppEnsureTplStates(); ppTplRender(); return; }
    if(ppPane === "tools") return ppToolLoad();
    if(ppToolWrites.size){
      var pane = ppPane, sid = ppEffectiveSid();
      return Promise.allSettled(Array.from(ppToolWrites)).then(function(){
        if(ppPane === pane && ppEffectiveSid() === sid) return ppAutoPreview();
      });
    }
    var s = ppState(ppPane);
    ppRenderEditor(s); ppPaintPreview(s);
    // 用户 m15846 图4：读到了布局却没拿到预览（预热那条路）时补一次，别让预览区空着。
    var p = (s.loaded && s.preview) ? ppPreview(s) : ppLoad(s,false);
    // 另一页只用来填「＋ 新增」下拉：等当前页首屏出来再读，别跟首屏抢请求。
    Promise.resolve(p).then(function(){ ppWarmLater(ppPane); }, function(){ ppWarmLater(ppPane); });
    return p;
  }

  // 数据比页面晚到时的补填：只重画 option / 勾选清单，不动已经填了一半的 textarea。
  function bindDecisionPage(){
    var box = document.getElementById("settings");
    if(!box || box.__promptBound) return;
    box.__promptBound = true;
    bindPmModuleDrag(box);
    function editorFor(t){ return t && t.closest ? t.closest("[data-pp-editor]") : null; }
    function inputChanged(e){
      var t = e.target;
      if(t && t.getAttribute && t.getAttribute("data-self-field")){
        var sst0 = ppState(t.getAttribute("data-self-kind"));
        var smi0 = Number(t.getAttribute("data-self-index"));
        var sm0 = (sst0 && sst0.layout && sst0.layout.modules) ? sst0.layout.modules[smi0] : null;
        if(sm0 && !ppInjected(sst0, sm0)){ sm0.content = String(t.value); ppChanged(sst0, false); }
        return;
      }
      var pbEdit = t && t.closest ? t.closest("[data-ppb-field='content']") : null;
      if(pbEdit){ ppPreviewEdit(pbEdit); return; }
      var root = editorFor(t);
      if(!root || !t.getAttribute) return;
      // 用户 m11792：子代理清单的勾选，勾上注入、取消排除。
      var presetId = t.getAttribute("data-pm-preset");
      if(presetId){
        var pst = ppState(root.getAttribute("data-pp-editor"));
        ppTogglePreset(pst, presetId, !!t.checked);
        return;
      }
      var finalId = t.getAttribute("data-pm-preset-final");
      if(finalId != null){
        ppTogglePresetFinal(finalId, !!t.checked);
        return;
      }
      var field = t.getAttribute("data-pm-field");
      if(field !== "label" && field !== "content" && field !== "text") return;
      var st = ppState(root.getAttribute("data-pp-editor")), at = Number(t.getAttribute("data-pm-index"));
      if(field === "content" && t.getAttribute("data-pm-promote")){
        var mod = st.layout && st.layout.modules ? st.layout.modules[at] : null;
        // 用户 m27528 第 5 条：只有正文真的跟原文不一样了才转「自写」。
        // 点开看看、重新渲染一遍、光标进去又出来，都不算改——以前一碰就悄悄复制出一份副本。
        if(mod && mod.type !== "text" && mod.type !== "custom"){
          if(ppTextSame(t.value, ppReferenceText(st, mod))){ return; }
          ppPromote(st, at, t.value); return;
        }
      }
      ppUpdateField(st,field,at,t.value,!!e.isComposing);
    }
    // 用户 m08755 第 6 条：实时窗的下拉 / 刷新，只重画这一页，不动布局草稿。
    box.addEventListener("change", function(e){
      var t = e.target;
      if(!t || !t.getAttribute || !t.getAttribute("data-rt-sid")) return;
      var ed = editorFor(t); if(!ed) return;
      var s = ppState(ed.getAttribute("data-pp-editor"));
      s.rtSid = String(t.value || ""); s.rtText = ""; s.rtInfo = "读取中…";
      ppRenderEditor(s);
      ppLoadWindowText(s).then(function(){ ppRenderEditor(s); ppPaintPreview(s); });
    }, true);
    box.addEventListener("click", function(e){
      var t = e.target;
      var rf = t && t.closest ? t.closest("[data-rt-reload]") : null;
      if(!rf) return;
      var ed = editorFor(t); if(!ed) return;
      var s = ppState(ed.getAttribute("data-pp-editor"));
      s.rtText = ""; s.rtInfo = "读取中…"; ppRenderEditor(s);
      ppLoadWindowText(s).then(function(){ ppRenderEditor(s); ppPaintPreview(s); });
      e.preventDefault();
    }, true);
    box.addEventListener("input",inputChanged);
    // 2026-12-02：模块名自动保存——输入法选完词、失焦、回车都立刻把名字存掉，
    // 不用再点右下角「保存全部改动」。
    function labelFieldTarget(t){
      if(!t || !t.getAttribute || t.getAttribute("data-pm-field") !== "label") return null;
      var root = editorFor(t);
      if(!root) return null;
      var st = ppState(root.getAttribute("data-pp-editor")), at = Number(t.getAttribute("data-pm-index"));
      var mod = (st && st.layout && st.layout.modules) ? st.layout.modules[at] : null;
      if(!mod) return null;
      return {st:st, at:at, mod:mod};
    }
    box.addEventListener("compositionend", function(e){
      var t = e.target, hit = labelFieldTarget(t);
      if(!hit) return;
      ppUpdateField(hit.st, "label", hit.at, t.value, false);
    });
    box.addEventListener("focusout", function(e){
      var t = e.target, hit = labelFieldTarget(t);
      if(!hit) return;
      ppScheduleLabelSave(hit.st, hit.mod, true, false);
    });
    box.addEventListener("keydown", function(e){
      if(e.key !== "Enter" || e.isComposing || e.keyCode === 229) return;
      var t = e.target, hit = labelFieldTarget(t);
      if(!hit) return;
      e.preventDefault();
      ppScheduleLabelSave(hit.st, hit.mod, true, false);
      if(t.blur) t.blur();
    });
    box.addEventListener("change",function(e){
      var t = e.target, root = editorFor(t);
      var tool = t && t.getAttribute && t.getAttribute("data-pm-tool");
      if(tool){
        var kind = t.getAttribute("data-tool-kind"), page = ppToolPage;
        if(!t.disabled && ppToolActive(page) && page.groups && (kind === "decision" || kind === "reply")){
          return ppToggleTool(page[kind], tool, !!t.checked);
        }
        if(!t.disabled && (ppPane === "reply" || ppPane === "decision")){
          // v17：快捷清单按当前页自己的 state 保存；决策页绝不再偷偷写回复名单。
          var quick = ppState(ppPane);
          if(quick && ppCurrent(quick)){
            var before = (quick.toolsSelected || []).map(String).indexOf(tool) >= 0;
            if(before !== !!t.checked) return ppToggleTool(quick, tool, !!t.checked);
            ppPaintPicker(quick, false, false);
          }
        }
        return;
      }
      if(root && t.getAttribute){
        if(t.getAttribute("data-pm-add") !== null){ ppAddRegion(root, t); return; }
        var field = t.getAttribute("data-pm-field");
        if(field === "type" || field === "enabled"){
          var stPM = ppState(root.getAttribute("data-pp-editor"));
          ppUpdateField(stPM,field,Number(t.getAttribute("data-pm-index")),field === "enabled" ? t.checked : t.value);
          // v4.34（用户 m13976 第 1/3 条）：勾「启用」以前只改草稿，不点右下角保存
          // 就等于没开 —— 决策页那个「系统动态段」正是这么勾了却没生效的：开关一眼
          // 就能看出变化，勾完直接存。
          if(field === "enabled") ppSave(stPM,false);
        }
        return; // Module fields have no data-k and never enter generic auto-save.
      }
      var key = t && t.getAttribute ? t.getAttribute("data-k") : "";
      if(key === "decision_tools"){
        var refSid = String(scopeSid || "");
        PP_REF_DIRTY[refSid] = (PP_REF_DIRTY[refSid] || 0) + 1;
        var s = ppState(ppPane);
        if(s.loaded){ s.notice = "工具待普通设置自动保存，引用随后刷新。"; ppPaintStatus(s); }
      }
      if(!t || !t.classList || !t.classList.contains("dtchk")) return;
      var hid = document.getElementById("dec-tools");
      if(!hid) return;
      hid.value = JSON.stringify(dPickedNow());
      hid.dispatchEvent(new Event("change",{bubbles:true}));
    });
    box.addEventListener("click",async function(e){
      var t = e.target;
      if(!t) return;
      // G5：输出格式折叠小组的展开 / 收起只切本机显示状态——不标脏、不保存、不发请求。
      var formatTg = t.closest ? t.closest("[data-pm-format-toggle='1']") : null;
      if(formatTg){
        if(typeof ppToggleFormatGroup === "function") ppToggleFormatGroup(formatTg);
        e.preventDefault(); return;
      }
      // 用户 m14129 第 2 条：右侧快照块标题栏的折叠按钮。
      var prevFold = t.closest ? t.closest("[data-ppb-fold]") : null;
      if(prevFold){ ppPrevFoldToggle(prevFold); e.preventDefault(); return; }
      var toolButton = t.closest ? t.closest("[data-tool-action]") : null;
      if(toolButton){ e.preventDefault(); return ppToolAction(toolButton); }
      var toolsTg = t.closest ? t.closest("[data-pm-tools-toggle='1']") : null;
      if(toolsTg){
        ppToggleToolsPanel(toolsTg);
        e.preventDefault(); return;
      }
      var presetsTg = t.closest ? t.closest("[data-pm-presets-toggle]") : null;
      if(presetsTg){
        ppToggleToolsPanel(presetsTg);
        e.preventDefault(); return;
      }
      // 用户 m9041 第 5 条：点左栏一行，右侧预览直接跳到对应那一块（并闪一下）。
      // 只认普通的行内空白 / 标题 / 说明文字：输入框、下拉、按钮、启用开关的 label、折叠头、
      // 工具勾选、工具清单面板都跳过，交给下面原有的 [data-pm-action] / 测试按钮 / zone 标签分支。
      // 拖动结束那一次 click 已经由 pmDragSuppressClick 在 window 捕获阶段吞掉，这里不用再判断。
      var jumpSec = t.closest ? t.closest("section.pm-module[data-pm-module]") : null;
      // G2：折叠组头不跳右栏预览——点「已启 X / Y ▸」或「群组」交给上面的 data-pm-format-toggle 只展开 / 收起，
      // 点组头其余任何地方只允许按住拖动整组（拖动由 pmDragDown 处理）；展开后的子项仍按自己的 data-pm-module 定位。
      if(jumpSec && !(jumpSec.classList && jumpSec.classList.contains("pm-format-group")) &&
         !t.closest("input,select,button,label,textarea,a,summary,.pm-tools-panel")){
        ppFocusModuleRow(jumpSec);
        return;
      }
      var tab = t.closest ? t.closest("[data-pp]") : null;
      if(tab){ ppSetPane(tab.getAttribute("data-pp")); e.preventDefault(); return; }
      // v4.10：右栏标题带上的「复制 / 放大」，以及模块正文折叠状态的记忆（折叠状态存在 s.open，重渲染后不丢）。
      // 用户 m18121：自定义页先只露标题，点一下就在那一列下面展开编辑框；再点一下收起。
      var pick = t.closest ? t.closest("[data-self-pick]") : null;
      if(pick){
        e.preventDefault();
        var pk = pick.getAttribute("data-self-pick") || "";
        var pkind = pk.split("#")[0];
        if(pkind === "decision" || pkind === "jev" || pkind === "reply"){
          ppTplSel[pkind] = (ppTplSel[pkind] === pk) ? "" : pk;
          ppTplRender();
        }
        return;
      }
      var selfBtn = t.closest ? t.closest("[data-self-act]") : null;
      if(selfBtn){
        e.preventDefault();
        var sact = selfBtn.getAttribute("data-self-act");
        var smk = selfBtn.getAttribute("data-self-kind");
        var smi = Number(selfBtn.getAttribute("data-self-index"));
        var sst = ppState(smk);
        if(sact === "del"){
          var sdMod = sst && sst.layout && Array.isArray(sst.layout.modules) ? sst.layout.modules[smi] : null;
          if(sdMod && sdMod.enabled !== false){
            mdAlert("这一段正在使用，先在提示词页取消勾选（解除使用），再删除。", {title:"不能删除"});
          }else{
            mdConfirm("删除后无法找回，确定删除这一段吗？", {title:"删除这一段", danger:true, ok:"删除"}).then(function(ok){
              if(ok) ppSelfDelete(smk, smi, true);
            });
          }
        }else if(sact === "save" && sst && sst.loaded){
        }else if(sact === "save" && sst && sst.loaded){
          ppSave(sst, false).then(function(ok){
            PP_SELF_NOTICE = ok ? "这一段已存进提示词。" : "";
            ppTplRender();
          });
        }else if(sact === "jump" && sst && sst.loaded){
          if(!sst.open) sst.open = {};
          sst.open[smi] = true;
          ppSetPane(smk);
          setTimeout(function(){
            var ed = ppEditorEl(smk);
            var card = ed ? ed.querySelector("[data-pm-module='" + smi + "']") : null;
            if(card && card.scrollIntoView) card.scrollIntoView({block:"center"});
          }, 80);
        }
        return;
      }
      var copyBtn = t.closest ? t.closest("[data-pp-copy]") : null;
      if(copyBtn){ ppCopy(copyBtn.getAttribute("data-pp-copy"), copyBtn); e.preventDefault(); return; }
      // 用户 m7468：右栏单块「复制」只把提示词正文写进剪贴板，不再新增模块副本。
      var blockCopyBtn = t.closest ? t.closest("[data-pm-action='copyblock']") : null;
      if(blockCopyBtn){ ppCopyBlock(blockCopyBtn); e.preventDefault(); return; }
      var expandBtn = t.closest ? t.closest("[data-pp-expand]") : null;
      if(expandBtn){
        var exKind = expandBtn.getAttribute("data-pp-expand");
        var exPane = document.querySelector(".pp-prev[data-pp-prev='" + exKind + "']");
        if(exPane){
          // 用户 m9770：按钮改成文字「全屏显示」，点开后写「退出全屏」。
          var big = exPane.classList.toggle("big");
          expandBtn.textContent = big ? "退出全屏" : "全屏显示";
          expandBtn.setAttribute("title", big ? "退出全屏" : "全屏显示");
        }
        e.preventDefault(); return;
      }
      var sum = t.closest ? t.closest("summary") : null;
      if(sum && sum.classList && sum.classList.contains("pm-sum")){
        var sumDet = sum.parentNode, sumEd = editorFor(sum);
        if(sumDet && sumEd){
          var sumKind = sumEd.getAttribute("data-pp-editor"), sumIx = Number(sumDet.getAttribute("data-pm-open"));
          // 点 summary 时浏览器还没翻转 open，等一拍再读。
          setTimeout(function(){ if(!isNaN(sumIx)) ppState(sumKind).open[sumIx] = !!sumDet.open; },0);
        }
      }
      // 用户 m13960 图11：试跑结果改成居中弹窗——右边那颗按钮打开，关闭按钮或点空白处关掉。
      if(t.classList && t.classList.contains("pp-test-modal")){ t.hidden = true; e.preventDefault(); return; }
      var testM = /^(dec|jev|rep)-test-(result|close)$/.exec(t.id || "");
      if(testM){
        var tBox = document.getElementById(testM[1] + "-test-box");
        if(tBox) tBox.hidden = testM[2] === "close";
        e.preventDefault(); return;
      }
      // 用户 m17185：清空试跑结果，把上面的预览空间还回去。
      if(t.id === "dec-test-clear" || t.id === "jev-test-clear" || t.id === "rep-test-clear"){
        ppTestClear(t.id.replace("-test-clear", ""));
        e.preventDefault(); return;
      }
      // 用户 m17185：预览框右上角的折叠按钮，默认展开。
      var capTg = t.closest ? t.closest(".pp-cap-tg") : null;
      if(capTg){
        var capBox = capTg.closest(".pp-prev-box");
        if(capBox){
          var folded = capBox.classList.toggle("folded");
          capTg.textContent = folded ? "\u25b8" : "\u25be";
          capTg.setAttribute("title", folded ? "展开" : "折叠");
        }
        e.preventDefault(); return;
      }
      if(t.id === "dec-test"){
        var ds = ppState("decision");
        if(ds.loaded && !ds.dirty && !ds.saving) dcTest();
        e.preventDefault(); return;
      }
      if(t.id === "jev-test"){
        var js2 = ppState("jev");
        if(js2.loaded && !js2.dirty && !js2.saving) jevTest();
        e.preventDefault(); return;
      }
      if(t.id === "rep-test"){
        var rs2 = ppState("reply");
        if(rs2.loaded && !rs2.dirty && !rs2.saving) repTest();
        e.preventDefault(); return;
      }
      // 用户 m13212 图1：「系统段 / 动态段」两个标签，点哪个就把藏着那个 select 的值换过去。
      var zoneBtn = t.closest ? t.closest("[data-pm-zone-pick]") : null;
      if(zoneBtn && !zoneBtn.disabled){
        var zRoot = editorFor(zoneBtn), zVal = zoneBtn.getAttribute("data-pm-zone-pick") === "dynamic" ? "dynamic" : "system";
        if(zRoot){
          var zBtns = zRoot.querySelectorAll("[data-pm-zone-pick]");
          Array.prototype.forEach.call(zBtns,function(b){ b.classList.toggle("on", b === zoneBtn); });
          var zSel = zRoot.querySelector("select[data-pm-zone]");
          if(zSel) zSel.value = zVal;
          var zState = ppState(zRoot.getAttribute("data-pp-editor"));
          if(zState) zState.zonePick = zVal;
        }
        e.preventDefault(); return;
      }
      var button = t.closest ? t.closest("[data-pm-action]") : null;
      if(!button || button.disabled) return;
      e.preventDefault();
      var s = ppState(button.getAttribute("data-pm-kind")), action = button.getAttribute("data-pm-action");
      var card = button.closest("[data-pm-recommendation]");
      if(card){
        if(action === "recommend-view") ppToggleRecommendation(button, card);
        else ppModuleAction(s, action, -1, card.getAttribute("data-pm-recommendation"));
        return;
      }
      if(action === "save"){ ppSave(s,false); return; }
      if(action === "reload"){
        if(s.dirty && !(await mdConfirm("重新读取会放弃这份未保存草稿。请先复制需要保留的改动，确定继续？",{danger:true,ok:"放弃草稿并读取"}))) return;
        ppLoad(s,true); return;
      }
      if(action === "inherit"){
        // 用户 m7468：模块布局改成只恢复默认模板、保留自定义；只有旧版整段布局仍走旧的继承保存。
        if(s.layout && s.layout.mode === "text"){
          if(!(await mdConfirm("旧版整段布局没法只恢复默认模板：会恢复默认并替换当前整段草稿。确定继续？",{danger:true,ok:"恢复并保存"}))) return;
          ppSave(s,true); return;
        }
        ppRestoreDefaultsAction(s); return;
      }
      if(action === "show-inactive"){
        // 用户 m25676：只切换右栏展示，不改布局、不保存。
        s.showInactive = !s.showInactive;
        ppPaintPreview(s);
        ppPaintStatus(s);
        return;
      }
      if(action === "notice-off"){ ppDismissNotice(s, button.getAttribute("data-pm-module") || ""); return; }
      if(action === "notice-adopt"){ ppAdoptDefault(s, Number(button.getAttribute("data-pm-index"))); return; }
      var root = editorFor(button), add = root ? root.querySelector("[data-pm-add]") : null;
      var zone = root ? root.querySelector("[data-pm-zone]") : null;
      ppModuleAction(s,action,Number(button.getAttribute("data-pm-index")),add ? add.value : undefined,
        zone ? zone.value : "");
    });
    var resizeFrame = 0;
    window.addEventListener("resize", function(){
      if(resizeFrame) return;
      resizeFrame = requestAnimationFrame(function(){
        resizeFrame = 0;
        if(ppIsPromptPage(curPage)) ppLayout();
        // 提示词两页共用 data-page="prompt" 的 DOM。
        var fitPage = ppIsPromptPage(curPage) ? "prompt" : curPage;
        document.querySelectorAll("#settings .setgrp[data-page='" + fitPage + "']").forEach(silentFitNotes);
      });
    });
  }

  // 用户 2026-11-06：转发消息处理是左右格式的分段按钮，说明跟着选中项走。
  function adminSync(list){
    var raw = JSON.stringify(list);
    if(configCache) configCache.admin_list = raw;
    var h = document.querySelector("#settings [data-k='admin_list']");
    if(h) h.value = raw;
    // 用户 m07085 第 1 条：名字行 / QQ 号行是同一份数据的两面，改一处两行一起刷新。
    // v3.53（用户本轮第 1 条）：只换胶囊，不碰 .adform 与 .chip-add。原来整块 innerHTML 重建，
    // 连正在点的「添加」按钮和两个输入框一起销毁重建——点一次就重建一次 DOM、输入框跟着失焦，
    // 所以手感发卡、连加两位要反复点。现在先摘旧胶囊，再把新胶囊插在「+」前面，表单节点原样留着；
    // 容器里还没有「+」（首屏 / 老结构）才退回整块重建一次，保证第一次渲染可用。
    syncAdminChips(document.querySelector("#settings [data-admin]"), list.map(adminNameChipHtml).join(""));
    syncAdminChips(document.querySelector("#settings [data-admin-qq]"), list.map(adminQqChipHtml).join(""));
    dirty = true;
    scheduleSave();
  }
  function adminCommit(form){
    if(!form) return;
    var ne = form.querySelector(".ad-name"), qe = form.querySelector(".ad-qq");
    var nmv = (ne && ne.value ? String(ne.value) : "").trim();
    var qqv = (qe && qe.value ? String(qe.value) : "").trim();
    if(!nmv && !qqv) return;   // 两项都空 = 没填，别加一个空胶囊
    var list = adminList();
    var dup = list.some(function(x){ return x.name === nmv && x.qq === qqv; });
    if(!dup) list.push({ name: nmv, qq: qqv });
    adminSync(list);
    // v3.53（用户本轮第 1 条）：加完不关浮层——清空两个框、把「+」继续藏着、焦点回名字框，
    // 连着加下一位不用再点一次「+」。只有 × / Esc / 两个框都空且失焦才收（见 closeAdminForm）。
    if(ne) ne.value = "";
    if(qe) qe.value = "";
    form.hidden = false;
    var addBtn = form.parentNode ? form.parentNode.querySelector(".chip-add") : null;
    if(addBtn) addBtn.hidden = true;
    if(ne && ne.focus) ne.focus();
  }

  // v3.33（用户 m51046 第 11 条）：不触发短语——一行开关 + 一份清单。
  // 用户 m07418：清单从「编辑清单」弹窗改成页内胶囊（跟外号 / 管理员一个手感），
  // 每个短语一枚 chip、末尾「+」点开输入框回车即加；清单本体仍是隐藏 input
  // （data-k=phrase_filter_list，ui_schema 里这个键的 type 是 string），collectSettings 照常提交。
  SET_GROUPS = (function mergeSectRows(list){
    var out = [];
    list.forEach(function(g){
      var last = out[out.length - 1];
      if(g.rowline && last && last.sect && !last._closed){
        (last.merged = last.merged || []).push(g);
        return;
      }
      if(last) last._closed = 1;
      out.push(g);
    });
    return out;
  })(SET_GROUPS);

  // User blacklist entries are staged separately from the two active modes.
  // 性能：整页表单 800+ 节点，首帧缓存和 loadSettings 回包都会重画一遍。
  // 同一份 HTML 不重复写 innerHTML（跟首页 renderCtxList 的 lastListSig 一个思路）。
  // 注意：跳过写入时后面的绑定逻辑照跑——它们都幂等，也不依赖「DOM 每次都是新的」。
  var lastSettingsSig = "";
  function renderSettings(force){
    var box = document.getElementById("settings");
    if(!schemaCache){ lastSettingsSig = ""; box.innerHTML = '<div class="empty">读取配置中…</div>'; return; }
    var used = {};
    // trigger_mode 由三个模式开关承载（不是普通行），标成已用，别被再渲染一份
    used["trigger_mode"] = 1;
    // 隐藏 input 承载 trigger_mode 的真值：collectSettings 只扫 [data-k]，
    // 三个模式开关本身不带 data-k（否则会被当成普通开关项提交 true/false）。
    var html = "<input type='hidden' id='trg-mode' data-k='trigger_mode' value='" + esc(trgModeValue()) + "'>";
    // v3.14（用户 m40145）：相邻的 split 组合成一个左右两栏块——左半身份（昵称/外号），
    // 右半 4 个开关；说明文字跟着 inline 行走名称右侧。
    // v3.15：列数不再写死 1——基础页两列（split:2）、触发页三档三列（split:3），
    // 相邻且同页同列数的组并进同一个 .split2 块，否则每列都会各自成一个窄盒。
    // v3.17（用户 m40932）：splitCols 由字符串改成数组，元素是 {key, html}。
    // 同一个 col 键的相邻组并进同一个 .col（基础页左列 = 身份 + 重试），
    // 不同 col 键（或没写 col）才另起一列。
    // v3.70（用户 m21533 第 3 条）：曲线与动态调整不对私聊开放——私聊作用范围下整组不画。
    var dmScope = !!scopeSid && cacheSidIsDM(scopeSid);
    // 用户 m19146（2026-12-18）：私聊页把「普通模式」+「进阶模式」合成「回复模式」三选一
    // （必回 / 决策 / JEV），三行互斥；不给右侧总开关，也不显示「使用中」。
    // 全局与群聊继续用原 SET_GROUPS，页面与行为都保持现状。
    var groups = SET_GROUPS;
    if(dmScope){
      groups = [];
      // 用户 m36286：私聊页再隐藏两项——「必回不等防抖」和静默过滤的「艾特别人」；
      // 键仍在 schema 与 configCache 里，保存时由 collectSettings 原样带回。
      var dmHidden = { jitter_skip_must_go: 1, silent_skip_at_other: 1, silent_skip_at_other_count: 1 };
      SET_GROUPS.forEach(function(g){
        if(g.p === "trigger" && g.t === "普通模式" && g.mode === "normal"){
          groups.push({ p: "trigger", t: "回复模式", col: "normal", split: 3, custom: "dmreply", keys: [] });
          return;
        }
        if(g.p === "trigger" && g.sect && g.t === "进阶模式") return;
        // 用户 m35549：节奏模式只管概率模式，私聊没有概率模式；并入它的「高级设置」小节在私聊页整块不画。
        if(g.p === "trigger" && g.sect && g.t === "高级设置") return;
        if(g.p === "trigger" && g.keys && g.keys.some(function(k){ return dmHidden[k]; })){
          var dmGroup = {};
          for(var dmk in g) dmGroup[dmk] = g[dmk];
          dmGroup.keys = g.keys.filter(function(k){ return !dmHidden[k]; });
          groups.push(dmGroup);
          return;
        }
        groups.push(g);
      });
    }
    var splitCols = [], splitPage = "", splitN = 0;
    function flushSplit(){
      if(!splitCols.length) return;
      var inner = "";
      // 每列存的是列内 body（可能多个 .sub），包 .col 这一步留到最后，
      // 这样同一列的第二组能直接追加进 body，不会掉到列外面。
      splitCols.forEach(function(it){
        inner += "<div class='col'" +
                 (it.key ? " data-col='" + esc(it.key) + "'" : "") + ">" + it.body + "</div>";
      });
      html += "<div class='setgrp' data-split='" + splitN + "' data-page='" + esc(splitPage) + "'><div class='split2'>" +
              inner + "</div></div>";
      splitCols = [];
      splitN = 0;
    }
    groups.forEach(function(g){
      if(dmScope && (g.mode === "bands" || g.mode === "adaptive")) return;
      // v3.93（用户 m07570 图1）：小标题组——只画一行标题，把下面几行归到它名下。
      // 没有 rows、不参与灰化，只是给「高级设置」这种分组线用。
      if(g.sect){
        // v4.09（用户 m17145 第 1 条）：标题与并进来的 rowline 行同处一个 .sub——
        // 以前每行各占一个 .sub.rowsub，行间凭空多出两层虚线内边距。
        var sectRows = "";
        (g.merged || []).forEach(function(mg){
          (mg.keys || []).forEach(function(k){ used[k] = 1; });
          sectRows += rowLineHtml(mg);
        });
        // 用户 m18050：小节标题右侧也能挂一枚琥珀提醒（进阶模式那句「多一次调用」）。
        var sectWarn = warnPills(g.warn);
        // 用户 m06021：小节标题右侧也能挂一句说明（进阶模式那句「开启产生额外调用」）——
        // 以前 sect 分支只画 warn 胶囊，note 写了也不显示。
        // 用户 m06705：带 noteGo 的说明画成高亮气泡，点一下切到对应页签。
        var sectNote = g.note ? ("<span class='gnt" + (g.noteGo ? " tip" : "") + "'" +
          (g.noteGo ? (" data-goto='" + esc(g.noteGo) + "'") : "") + ">" + esc(g.note) +
          (g.noteGo ? "<i class='arw'>›</i>" : "") + "</span>") : "";
        var sectSub = "<div class='sub sect'><h3><span class='gt'>" + esc(g.t) + "</span>" + sectWarn + sectNote + "</h3>" +
                      (sectRows ? ("<div class='rows'>" + sectRows + "</div>") : "") + "</div>";
        if(g.split){
          var sn0 = g.split, sCol0 = g.col || "";
          if(splitCols.length && (splitPage !== (g.p || "basic") || splitN !== sn0)) flushSplit();
          splitPage = g.p || "basic";
          splitN = sn0;
          var lastS0 = splitCols[splitCols.length - 1];
          if(sCol0 && lastS0 && lastS0.key === sCol0) lastS0.body += sectSub;
          else splitCols.push({ key: sCol0, body: sectSub });
        } else {
          flushSplit();
          html += "<div class='setgrp' data-page='" + esc(g.p || "basic") + "'>" + sectSub + "</div>";
        }
        return;
      }
      var rows = "", probeField = null;
      (g.keys || []).forEach(function(k){
        // v3.92（用户 m06951）：rowline 组的键由 rowLineHtml 一次画完，这里只标已用。
        if(g.rowline){ used[k] = 1; return; }
        var f = schemaCache[k];
        if(!f) return;
        // v3.44：成对行的数值键（jitter_seconds / *_minutes …）在开关那一行就渲染完了，
        // 这里直接跳过——否则会再出一行重复的裸数字框。
        if(used[k]) return;
        used[k] = 1;
        // 统计组把用量探针开关直接并进标题行右侧，不再另起一行/套内框。
        if(g.custom === "probe" && k === "usage_probe_enabled"){ probeField = f; return; }
        // v3.54：配额（两行「开关+数字框」）与缓存记录（先表后设置）都由 custom 块整块画，
        // 这里只把键标成已用，免得它们再渲染一份重复行。
        if(g.custom === "quota" || g.custom === "cache" || g.custom === "show" || g.custom === "img" || g.custom === "gif") return;
        // v3.33：开关与清单合成一个两行块，别各占一行
        if(k === "phrase_filter_enabled") return;
        if(k === "phrase_filter_list"){ rows += phraseRowHtml(); return; }
        // v3.41（第 6 条）：普通模式组的这两项自带模式开关，开关挂在行尾
        if(g.sub && SUBROW_MODE[k]){ rows += paramRowHtml(k, f, SUBROW_MODE[k]); return; }
        // v3.70（用户 m21533 第 1 条）：休息时段是「起止两个下拉 + 开关」，单独画
        if(k === "rest_mode_enabled"){ used["rest_start"] = 1; used["rest_end"] = 1; rows += restPairHtml(); return; }
        // 用户 m03059：两个开关并成一排（静默兜底 ↔ 休息静默），值改成数组
        // [右边那项的键, 左边数字键, 右边数字键]，数字键也要标 used。
        if(SW_PAIR[k]){
          var sp = SW_PAIR[k];
          used[sp[0]] = 1;
          if(sp[1]) used[sp[1]] = 1;
          if(sp[2]) used[sp[2]] = 1;
          rows += swPairHtml(k, sp[0], sp[1], sp[2]);
          return;
        }
        // v3.44（用户 m04471 第 5 条）：开关 + 数值并成一行；数值键标 used 交给下一轮跳过
        // 用户 m06372：静默过滤三行两格（SILENT_ROWS / SILENT_NUMS 在 lib-2.js），
        // 每格自带数字框；这一行涉及的开关键与数字键全部标 used，免得再渲染出重复行。
        if(Object.prototype.hasOwnProperty.call(SILENT_ROWS, k)){
          var sr = SILENT_ROWS[k];
          for(var si = 0; si < sr.length; si++){
            used[sr[si]] = 1;
            var sn = SILENT_NUMS[sr[si]] || [];
            for(var sj = 0; sj < sn.length; sj++) used[sn[sj]] = 1;
          }
          rows += silentRowHtml(sr[0], sr[1]);
          return;
        }
        if(PAIR_NUM[k]){ used[PAIR_NUM[k]] = 1; rows += pairRowHtml(k, PAIR_NUM[k]); return; }
        rows += rowHtml(k, f);
      });
      // v3.92（用户 m06951 第 4 条）：rowline 组没有单独标题行，整组就是那一行。
      if(g.rowline){ rows += rowLineHtml(g); }
      // v3.15：进阶模式还没做，只占位——没有键也要画出来，否则那一列空着像漏了
      // v3.28：时段曲线是一整块自定义控件（迷你预览 + 编辑按钮），不是普通行
      if(g.custom === "bands"){ used["time_bands"] = 1; used["bands_enabled"] = 1; rows += bandsBlockHtml(); }
      // v3.40（用户本轮第 5 条）：唤醒组是纯自定义块（三行 × 两个开关）。六个键都在这里标成已用，
      // 否则它们没进 keys，会再渲染一遍重复行。
      if(g.custom === "wake"){
        used["mention_trigger"] = 1; used["mention_always_reply"] = 1;
        used["nickname_wake"] = 1; used["nickname_wake_always_reply"] = 1;
        used["name_wake"] = 1; used["name_wake_always_reply"] = 1;
        // 用户 m00363：组里多出的「休息时段」一行，两个键同样标成已用
        used["rest_wake_trigger"] = 1; used["rest_wake_always"] = 1;
        rows += wakeRowsHtml();
      }
      // v3.50（用户 m06761 第 7 条）：管理员是纯自定义块（胶囊列表 + 添加表单）。
      // admin_list 与老的两个键都标成已用，免得它们再渲染一份。
      if(g.custom === "admins"){
        used["admin_list"] = 1; used["admin_name"] = 1; used["admin_id"] = 1;
        rows += adminRowsHtml();
      }
      if(g.custom === "pricing"){ rows += pricingBlockHtml(); }
      // 统计组：卡片直接铺在「统计 | 说明 … [开关]」标题行下方，取消多余内嵌外框。
      var probeHeadCtl = "";
      if(g.custom === "probe"){
        if(probeField){
          probeHeadCtl = "<span class='probe-hd-ctl'>" + defaultBadge(probeField, "usage_probe_enabled") +
            fieldControl("usage_probe_enabled", probeField, configCache.usage_probe_enabled, UNIT_TEXT.usage_probe_enabled) + "</span>";
        }
        rows = probeNamesBlockHtml();
      }
      // v3.54（用户本轮第 3 条）：配额两行——开关 + 数字框 + 一句说明，见 quotaRowsHtml。
      if(g.custom === "quota"){ rows += quotaRowsHtml(); }
      // 用户 m17752：显示条数三行（回复记录 / 决策记录 / 窗口快照），每行右侧两个数字框。
      if(g.custom === "show"){ rows += showRowsHtml(); }
      // 用户 m09851：窗口页「图片」组——两个看图开关 + 框架那边的图片压缩四项。
      // 用户 m27095：动图三档是分段按钮（一次只能选一个），整块由 gifBlockHtml 画。
      if(g.custom === "gif"){ rows += gifBlockHtml(); }
      if(g.custom === "img"){ rows += imgBlockHtml(); }
      // v3.54（用户本轮第 4 条）：缓存整块——表格 + 合计 + 没进表的兜底行 + 按类型清空（v3.56 起这一页叫「缓存记录」）。
      // 三个上限行也在 cacheBlockHtml 里画（表格要排在最前面），所以 keys 那轮只标已用。
      if(g.custom === "cache"){ rows += cacheBlockHtml(); }
      // 用户 m06193：用户黑名单整块（总表 + 解黑）
      if(g.custom === "ublack"){ rows += ublackBlockHtml(); }
      // m01209 图3：决策侧不再引用人格（人格改为提示词页里的「角色扮演（Persona）」模块挑文件），
      // 这块卡片整段撤掉，只留模型与重试、工具勾选。
      if(g.custom === "dmodel"){ rows += dmodelBlockHtml(); }
      // 用户 m02993 图7：决策这边不再单列「决策可用的工具」——工具改成提示词页的
      // 「工具说明」模块，勾一次两边都用同一份。
      // v3.92（用户 m06951 第 5~7 条）：提示词页整页一块——子页签 + 左设置右预览。
      if(g.custom === "promptpage"){ rows += promptPageBlockHtml(); }
      if(g.custom === "dmreply"){
        used["advanced_enabled"] = 1;
        used["jev_enabled"] = 1;
        rows += dmReplyHtml();
      }
      if(!rows && !g.dev) return;
      // 分组说明（v3.09）：私聊页只有三项，光看键名分不清三种策略怎么互斥
      // v3.40（用户本轮第 6 条）：说明从标题下面一整行灰字改成标题右侧一行内联小字（.gnt），
      // 分栏里超长就省略号截断，全文留在 title 里；标题行不被撑高。
      // v3.41（用户本轮第 4 条）：最后一处整行说明（唤醒组的「必回」）也挪进标题右侧，
      // gnote 这套渲染分支随之删掉，不再有标题下面的独立说明行。
      var note = g.note ? ("<span class='gnt'>" + esc(g.note) + "</span>") : "";
      // 2026-11-08：缓存记录那句作用范围说明从表格上面挪到标题右边（文字由 renderCacheScopeOptions 写）。
      if(g.custom === "cache") note = "<span class='gnt' id='cache-scope-hint'>" + esc(cacheScopeHintText()) + "</span>";
      // 三列里哪一档正在生效（mode）由 refreshModeBadges 按 trigger_mode 的值点亮
      // v3.86（用户 m04620）：g.todo 给「功能还没做完、先别当真」的组挂个小标（摘要组）。
      var badge = g.mode ? "<span class='h3use' data-mode='" + esc(g.mode) + "' hidden>使用中</span>"
                : (g.dev ? "<span class='h3use dev'>开发中</span>" : "")
                  || (g.todo ? "<span class='h3use todo'>" + esc(g.todo) + "</span>" : "");
      var body = rows ? ("<div class='rows'>" + rows + "</div>")
                 : ("<div class='phbox'><b>还在做</b>这一档要模型读完整轮消息再判，等模型接入后开放；" +
                    "先用上面两档。</div>");
      // 用户 m38046：「裁切去噪」栏目下的总示例面板（按当前开关状态实时重画）。
      var cndHead = g.cndTotal ? cndLongBtnHtml() : "";
      // v3.16（用户 m40583）：每列标题右侧一个开关，点它就切到这一档（互斥，见 syncModeUI）。
      // 开关不带 data-k——它的值写进 #trg-mode，不走普通表单路径。
      // v3.17：colKey 只用来决定「哪些组并进同一列」（基础页 left/right）；
      // 模式开关只有触发页三档才有，不能跟着 col 一起出现，所以单独用 modeKey 判断。
      var colKey = g.col || g.mode || (g.dev ? "dev" : "");
      // v3.53（用户本轮第 4 条）：dev 列不再生成标题上的模式开关——那一列现在装的是真开关
      // （advanced_enabled）和退避，整列 .off 会把 pointer-events 一起关掉，点了没反应。
      var modeKey = g.mode || "";
      // v3.33（第 9 条）：曲线那一列的开关就是 bands_enabled（值直接从表单提交），
      // 另外两档仍是「切到这一档」的入口，不带 data-k（它们的值写进 #trg-mode）。
      // v3.71（用户 m23596 第 4 条）：曲线开关的初始勾选状态必须从配置来。
      // 原来这个 input 从不带 checked，全靠 syncModeUI() 事后写——而 syncModeUI 又是
      // 从「DOM 里这个 input」读 bandsOn()，于是永远读到 false：配置里开着曲线，
      // 一进设置页就被刷成关闭（用户「回首页再回设置就变回去了」就是这一条）。
      var bCfgOn = !!(configCache && configCache.bands_enabled);
      var h3sw = modeKey ? ("<label class='msw' data-msw='" + esc(modeKey) + "'>" +
                           "<input type='checkbox'" + (modeKey === "bands" ? " data-k='bands_enabled'" + (bCfgOn ? " checked" : "") : "") +
                           "><span class='tr' data-on='使用中' data-off='未使用'></span></label>") : "";
      // v3.41（第 6 条）：原来那条 .subsw（计数 / 概率两个子开关）取消——两个开关已经并进
      // 各自的参数行（见 paramRowHtml），g.sub 现在是「这一组用行内开关切档」的标记。
      // v3.92：rowline 组不画标题行——标题已经在那一行里了。
      var inner = (g.rowline || g.bare) ? ("<div class='rows'>" + rows + "</div>")
        : (g.custom === "probe"
          ? ("<h3 class='probe-h3'><span class='gt'>" + esc(g.t) + "</span>" + warnPills(g.warn) + badge + note + probeHeadCtl + "</h3>" + rows)
          // 用户 m05550：普通组也能在组名右边挂警告色胶囊（跟 sect 分支的 sectWarn 一个样式）。
          : ("<h3><span class='gt'>" + esc(g.t) + "</span>" +
             warnPills(g.warn) +
             badge + note + h3sw + cndHead + "</h3>" + body));
      if(g.split){
        var n = g.split;
        if(splitCols.length && (splitPage !== (g.p || "basic") || splitN !== n)) flushSplit();
        splitPage = g.p || "basic";
        splitN = n;
        // 每组的标题 + 说明 + 行包一层 .sub：一列里有两组时靠它拉开间距、加分隔线
        var sub = "<div class='sub" + (g.custom === "bands" ? " sub-bands" : "") +
                  (g.rowline ? " rowsub" : "") + "'" +
                  (g.compact ? " data-compact='1'" : "") +
                  (g.grp ? " data-grp='" + esc(g.grp) + "'" : "") + ">" + inner + "</div>";
        var last = splitCols[splitCols.length - 1];
        if(colKey && last && last.key === colKey){
          last.body += sub;
        } else {
          splitCols.push({ key: colKey, body: sub });
        }
        return;
      }
      flushSplit();
      var cpt = (g.compact ? " data-compact='1'" : "") + (g.solo ? " data-solo='1'" : "");
      // v3.53（用户本轮第 2/4 条）：非分栏的整幅块也要能定位（私聊策略就在这一支里），
      // 灰化逻辑只认 data-grp，不再按 data-page 猜页签。
      var gpt = g.grp ? (" data-grp='" + esc(g.grp) + "'") : "";
      // 提示词两页共用这一块 DOM：data-page 仍是 prompt（群聊），data-page-alt 让私聊提示词页
      // 也能认领它；不复制第二份，杜绝 #pp-edit-* / #pp-head-* 等 id 重复。
      var altPage = g.custom === "promptpage" ? " data-page-alt='prompt_dm'" : "";
      var probeCls = g.custom === "probe" ? " probe-flat" : "";
      html += "<div class='setgrp" + probeCls + "'" + cpt + gpt + altPage + " data-page='" + esc(g.p || "basic") + "'>" + inner + "</div>";
    });
    flushSplit();
    // 观察窗那套设置早就下线了（v2.19），留在表单里只会让人以为是新东西
    // v3.09：enabled 由首页开关负责、takeover_default_chat 已并入 decision_enabled，
    // 两个都不再单独露脸，否则会落进表单里让人以为还能单独关。
    // v3.10：wake_words 也进这里——「外号」已经能当唤醒词用，再留一个手填短语框是重复入口。
    // 只是不显示，值照旧保留（collectSettings 会把它原样提交回去）。
    // v3.11：bot_qq 也从表单里撤掉——插件会自己从框架适配器配置里读 bot_pid。
    // v3.13：window_enabled 也撤出表单（核心功能，后端强制开启）
    // v3.32：silent_trigger_minutes 也撤出表单——静默超时只在「群安静下来且还压着没消化的消息」时
    // 触发一次（新消息来了会重置），等待时长没必有暴露给用户，固定按后端默认 30 分钟走。
    // v3.33：silent_trigger_minutes 重新放回表单（静默与休息组），short_msg_chars 下线
    // （被「不触发短语」取代，后端也不再读它）。
    // v3.53（用户本轮第 3 条）：配额改成「每小时 / 每天」两个开关后，旧的 quota_enabled /
    // quota_mode / quota_ratio_percent 全部退役——schema 里已经删了，这里再兜一层，
    // v3.56（用户本轮第 7 条）：「其他」页签撤掉，schema 里没分组的键不再兜底渲染——
    // 老键（observe_* / quota_* / trace_enabled 等）早就从 schema 删了，这一手只会凭空长出第五个页签。
    // 上面那一串 used 标记照旧留着：同一个键被两个分组画两遍才是真问题。
    if(force || html !== lastSettingsSig){
      mcClose();
      box.innerHTML = html;
      ublkFloat(box);
      lastSettingsSig = html;
    }
    // v3.92（用户 m06951 第 5 条）：提示词页的预览自动跑，不用点按钮。
    bindDecisionPage();
    // 用户 m24259：整页重画之后把「效果预览」面板恢复回去，别让用户点开又被合上。
    gifPvAfterRender();
    setTimeout(ppAutoPreview, 0);
    // v3.13（用户 m39983）：锁定项——控件禁用、名称后标「已锁定」，值照旧随表单提交
    Array.prototype.forEach.call(box.querySelectorAll("[data-row]"), function(row){
      var k = row.getAttribute("data-row");
      if(!LOCKED[k]) return;
      row.classList.add("locked");
      Array.prototype.forEach.call(row.querySelectorAll("input,select"), function(n){ n.disabled = true; });
      var nm = row.querySelector(".nm");
      if(nm && !nm.querySelector(".lk")) nm.insertAdjacentHTML("beforeend", "<span class='lk'>已锁定</span>");
    });
    if(scopeSid){
      // 单群模式：不在白名单里的键是全局项，置灰并禁止编辑
      Array.prototype.forEach.call(box.querySelectorAll("[data-row]"), function(row){
        var k = row.getAttribute("data-row");
        if(scopeKeys.indexOf(k) >= 0 || (k === "dm_reply_always" && cacheSidIsDM(scopeSid))) return;
        row.classList.add("ro");
        Array.prototype.forEach.call(row.querySelectorAll("input,select"), function(n){ n.disabled = true; });
      });
    }
    paintOwnRows();
    mountDmLegends();
    // 用户 m10749 第 1 条：首帧 / 重绘后配额两档的灰化状态要跟上（开关可能被另一档顶掉）
    paintQuotaMutex();
    refreshModeBadges();
    bindBandBox();
    bindCacheClear();
    mountCacheBlock();   // v3.62：装「作用范围」选择器 + 按当前作用域重画缓存表（真值等 loadCacheStats 回来再刷）
    mountProbeNames();   // 用户本轮第 4 条：装「插件命名」块（接口没上线就整块不显示）
    renderTabs();
    // G7：试跑弹窗挂到 document.body 顶层（防重复 id），并按当前 kind+sid 恢复上次结果。
    if(typeof ppEnsureTestModals === "function") ppEnsureTestModals();
    if(typeof ppTestRestore === "function") ppTestRestore(ppPane);
  }

  // 用户本轮第 4 条：插件命名——先按插件自己报的名字自动命名（probe-plugins 的 auto_name），
  // 想改的在「统计」组里单独覆盖（probe-names 的 override），留空就是恢复自动。
  // 后端接口没上线时整块不显示：请求失败就保持 hidden，不报错、不挡别的设置项。
  var probeNamesData = null, probeNamesLoading = false, probeNamesAt = 0;
  var probeNamesMsg = "", probeNamesMsgTone = "";

  function probeNamesBlockHtml(){
    return "<div class='pm-probe' id='pm-probe-names' hidden></div>";
  }

  var PROBE_ICO_COLORS = ["#6366f1", "#3b82f6", "#10b981", "#f59e0b", "#ec4899", "#06b6d4", "#8b5cf6"];
  function probeIcoColor(id){
    var s = String(id || ""), h = 0;
    for(var i = 0; i < s.length; i++){ h = (h * 31 + s.charCodeAt(i)) % 997; }
    return PROBE_ICO_COLORS[h % PROBE_ICO_COLORS.length];
  }
  var probeEditPid = "", probeEscCancel = false;
  var PROBE_EDIT_SVG = "<svg viewBox='0 0 24 24' width='13' height='13' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><path d='M12 20h9'/><path d='M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4Z'/></svg>";
  var PROBE_UNDO_SVG = "<svg viewBox='0 0 24 24' width='13' height='13' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><path d='M3 7v6h6'/><path d='M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13'/></svg>";
  function probeNamesRowsHtml(){
    var list = (probeNamesData && probeNamesData.plugins) || [];
    var out = "<div class='pm-probe-grid'>";
    list.forEach(function(p){
      var pid = String((p && p.plugin_id) || "");
      var auto = String((p && p.auto_name) || pid);
      var ov = String((p && p.override) || "");
      var shown = ov || auto;
      var editing = (probeEditPid === pid);
      var iconUrl = String((p && p.icon_url) || "");
      var initCh = (auto || pid || "?").slice(0, 1).toUpperCase();
      var icoBg = probeIcoColor(pid);
      // 插件重载后走后端钉好 MIME 的 icon_url；还没重载时退回 KiraAI 自带 /api/plugins/<pid>/icon
      // （同一个源，靠 kira_token cookie 鉴权）。两级都失败才退到字标，绝不留裂图或蓝底蓝字。
      var coreIcon = "/api/plugins/" + encodeURIComponent(pid).replace(/'/g, "%27") + "/icon";
      var primaryIcon = iconUrl || coreIcon;
      var fallbackIcon = (iconUrl && iconUrl !== coreIcon) ? coreIcon : "";
      var onErr = fallbackIcon
        ? "if(!this.dataset.fb){this.dataset.fb='1';this.src='" + esc(fallbackIcon) + "';}else{this.style.display='none';this.nextElementSibling.style.display='inline-flex';}"
        : "this.style.display='none';this.nextElementSibling.style.display='inline-flex';";
      var icoHtml = "<span class='pm-probe-ico'>" +
        "<img src='" + esc(primaryIcon) + "' alt='' loading='eager' decoding='async' onerror=\"" + onErr + "\">" +
        "<span class='pm-probe-ico-fb' style='display:none;background:" + icoBg + ";color:#fff'>" + esc(initCh) + "</span>" +
        "</span>";
      var kindPills = "";
      var kindList = (p && p.kinds && p.kinds.length) ? p.kinds : [];
      if(Object.prototype.toString.call(kindList) !== "[object Array]") kindList = [];
      kindList.forEach(function(k){
        var kl = String(k || "").toLowerCase();
        if(!kl) return;
        kindPills += "<span class='pm-probe-cat cat-" + esc(kl) + "'>" + esc(kl.toUpperCase()) + "</span>";
      });
      var cardTitle = pid + (ov ? (" · 原名：" + auto) : "");
      var nameRow = editing
        ? "<div class='pm-probe-name-row'>" +
            "<input class='pm-probe-in' type='text' data-pid='" + esc(pid) + "' placeholder='" + esc(auto) + "' value='" + esc(ov || auto) + "' aria-label='修改 " + esc(auto) + " 显示名'>" +
          "</div>"
        : "<div class='pm-probe-name-row'>" +
            "<button type='button' class='pm-probe-name-btn' data-probe-edit='" + esc(pid) + "' title='点击改名（原名：" + esc(auto) + "）'>" +
              "<b>" + esc(shown) + "</b>" +
              "<span class='pm-probe-pen'>" + PROBE_EDIT_SVG + "</span>" +
            "</button>" +
            (ov
              ? "<button type='button' class='pm-probe-undo' data-probe-undo='" + esc(pid) + "' title='撤回自定义名，恢复：" + esc(auto) + "' aria-label='恢复默认名'>" + PROBE_UNDO_SVG + "</button>"
              : "") +
          "</div>";
      out += "<div class='pm-probe-card" + (editing ? " editing" : "") + (ov ? " renamed" : "") + "' data-probe-card='" + esc(pid) + "' title='" + esc(cardTitle) + "'>" +
        icoHtml +
        "<div class='pm-probe-body'>" +
          nameRow +
          "<div class='pm-probe-sub'><span class='pm-probe-pid'>" + esc(pid) + "</span>" + kindPills + "</div>" +
        "</div>" +
      "</div>";
    });
    out += "</div>";
    out += "<div class='pm-probe-msg" + (probeNamesMsgTone ? (" " + probeNamesMsgTone) : "") + "'>" + esc(probeNamesMsg) + "</div>";
    return out;
  }

  function paintProbeNames(){
    var box = document.getElementById("pm-probe-names");
    if(!box) return;
    var list = (probeNamesData && probeNamesData.plugins) || [];
    if(!list.length){ box.hidden = true; box.innerHTML = ""; return; }
    box.innerHTML = probeNamesRowsHtml();
    box.hidden = false;
    bindProbeNames();
    if(probeEditPid && box.querySelector){
      var act = box.querySelector(".pm-probe-in");
      if(act){
        try{ act.focus(); if(act.select) act.select(); }catch(e){}
      }
    }
  }

  function bindProbeNames(){
    var box = document.getElementById("pm-probe-names");
    if(!box || !box.querySelectorAll) return;
    Array.prototype.forEach.call(box.querySelectorAll(".pm-probe-name-btn"), function(btn){
      btn.addEventListener("click", function(){
        var pid = btn.getAttribute("data-probe-edit") || "";
        if(!pid) return;
        probeEditPid = pid;
        probeEscCancel = false;
        paintProbeNames();
      });
    });
    Array.prototype.forEach.call(box.querySelectorAll(".pm-probe-undo"), function(btn){
      btn.addEventListener("click", function(){
        var pid = btn.getAttribute("data-probe-undo") || "";
        if(!pid) return;
        probeEditPid = "";
        probeSaveName(pid, "");
      });
    });
    Array.prototype.forEach.call(box.querySelectorAll(".pm-probe-in"), function(inp){
      var pid = inp.getAttribute("data-pid") || "";
      var auto = inp.getAttribute("placeholder") || "";
      var commit = function(){
        if(probeEscCancel){ probeEscCancel = false; probeEditPid = ""; paintProbeNames(); return; }
        var val = String(inp.value || "").trim();
        probeEditPid = "";
        // 与原名一致或留空 = 清掉覆盖恢复默认；未改动则只收起输入框。
        var cur = "";
        var list = (probeNamesData && probeNamesData.plugins) || [];
        for(var i = 0; i < list.length; i++){
          if(String(list[i].plugin_id || "") === pid){ cur = String(list[i].override || ""); break; }
        }
        var next = (!val || val === auto) ? "" : val;
        if(next === cur){ paintProbeNames(); return; }
        probeSaveName(pid, next);
      };
      inp.addEventListener("blur", commit);
      inp.addEventListener("keydown", function(ev){
        if(!ev) return;
        if(ev.key === "Escape" || ev.keyCode === 27){
          ev.preventDefault();
          probeEscCancel = true;
          inp.blur();
        }else if(ev.key === "Enter" || ev.keyCode === 13){
          ev.preventDefault();
          inp.blur();
        }
      });
    });
  }

  function setProbeMsg(text, tone){
    probeNamesMsg = String(text || "");
    probeNamesMsgTone = String(tone || "");
    var box = document.getElementById("pm-probe-names");
    var el = (box && box.querySelector) ? box.querySelector(".pm-probe-msg") : null;
    if(!el) return;
    el.textContent = probeNamesMsg;
    el.className = "pm-probe-msg" + (probeNamesMsgTone ? (" " + probeNamesMsgTone) : "");
  }

  function loadProbeNames(){
    if(probeNamesLoading) return;
    if(!probeNamesData){
      var cached = cacheGet("probe_plugins_v2");
      if(cached && Array.isArray(cached.plugins) && cached.plugins.length){
        probeNamesData = cached;
        paintProbeNames();
      }
    }
    probeNamesLoading = true;
    probeNamesAt = Date.now();
    mdFetch(API + "/probe-plugins", { credentials: "same-origin" })
      .then(function(r){ if(!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function(d){
        probeNamesLoading = false;
        var list = (d && d.plugins) || [];
        probeNamesData = (d && d.ok !== false && list.length) ? { plugins: list } : null;
        if(probeNamesData) cachePut("probe_plugins_v2", probeNamesData);
        paintProbeNames();
      })
      .catch(function(){
        probeNamesLoading = false;
        if(!probeNamesData) paintProbeNames();
      });
  }

  function probeSaveName(pid, name){
    var names = {};
    names[pid] = String(name || "").trim();
    setProbeMsg("保存中…", "");
    mdFetch(API + "/probe-names", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ names: names })
    })
      .then(function(r){ if(!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function(d){
        if(d && d.ok === false) throw new Error("save rejected");
        setProbeMsg("已保存，价目页下次刷新就用新名字。", "ok");
        if(typeof pricingForgetNames === "function") pricingForgetNames();
        probeNamesData = null;
        probeNamesLoading = false;
        probeNamesAt = 0;
        loadProbeNames();
      })
      .catch(function(){
        setProbeMsg("保存失败，稍后再试。", "bad");
      });
  }

  function mountProbeNames(){
    if(probeNamesData){ paintProbeNames(); return; }
    if(probeNamesLoading) return;
    if(probeNamesAt && Date.now() - probeNamesAt < 30000) return;
    loadProbeNames();
  }

  // 单群（独立配置）页：把本群真正写过的行标出来（用户 m02580：与全局不同的选项要淡橙底）。
  // 判断依据是 overrideCache（本群写过的键）。一行里可能有两个键（休息时段起止）或一列表，
  // 所以除 data-row 还要扫行内 [data-k]，任一命中就算这行是独立配置。
  // 一行算不算「本群独立配置」：只要这行涉及的任一键写在 overrideCache 里就算。
  // 抽成纯函数，离线测试能直接判，不用造一整套 DOM。
  function trgSet(v){
    if(ADAPTIVE_PAUSED && v === "adaptive"){ paintAdaptiveRow(); return; }
    var el = document.getElementById("trg-mode");
    var nv = (v === "probability") ? "probability" : (v === "adaptive" ? "adaptive" : "count");
    if(el) el.value = nv;
    // 同步写回缓存：切页签会整块重建表单，重建时隐藏 input 的值取自 configCache，
    // 不写回的话点了开关再切页签会看到旧模式（保存的也会是旧值）。
    if(configCache) configCache.trigger_mode = nv;
    bandStatsAfterSave = nv === "adaptive" ? scopeSid : null;
    syncModeUI();
    dirty = true;
    saveNow();   // v3.71：切模式是离散动作，立刻存（防抖会被「马上点回首页」吃掉）
  }
  // 曲线总闸（v3.33 第 9 条）：标题上的开关就是 bands_enabled，值直接从表单提交
  function paintFromCache(){
    // 作用域下拉先直出（v3.09）：它跟表单无关，每次进页面都要填。不直出的话
    // 首帧只有一个空框，等 /context-sessions 回来才出现「全局设置」——用户说的
    // 「切到设置页下拉框闪一下」就是这个。宽度已在 CSS 固定，选项多了也不抖。
    var sc = cacheGet("scopes");
    if(sc && sc.list && sc.list.length){
      aliasCache = sc.aliases || aliasCache;
      sessCache = sc.list;
      renderScopeOptions(sc.list);
    }
    if(scopeSid) return;
    var c = cacheGet("set");
    if(!c || !c.schema || !Object.keys(c.schema).length) return;
    schemaCache = c.schema;
    configCache = c.config || {};
    boundsCache = c.bounds || {};
    // 用户 m14921：框架那边的图片压缩四项也一起缓存，热刷新首帧就有真实行，
    // 不会先画「读取框架配置失败」再长出来。
    coreImgCache = c.coreImg || null;
    renderSettings();
    dcRefresh();
    // 这里不再把说明改成「刷新中…」：宽度一变，右边的按钮就像被推了一下
    //（用户 m07864 第 1 条）。首帧用的就是上次记下的那句，接口回来再校正数字。
  }

  // 只显示当前页的组；输入框全都在 DOM 里，切页不影响自动保存（值一直在表单里）
  // v3.51（用户 m07385 第 2 条）：淡入动画只在「人点页签」时播。以前每次 renderTabs 都播，
  // 而进页面会连渲染两次（缓存一次 + 拉回配置一次），于是看到内容闪两下。
  // 用户 m10962：提示词 / 缓存记录 / 黑名单这三页不要悬浮提示——能不用悬浮就不用悬浮。
  // 这三页的内容会反复重画（改提示词、拉缓存数据、加删黑名单），所以在 #settings 上挂一个
  // MutationObserver，每次重画后把这三页里的 title 摘掉。导航条和左边那排会话卡片不在
  // #settings 里，别的页也不在名单里，都不受影响。
  var NOTIP_PAGES = { prompt: 1, log: 1, blacklist: 1 };
  // 仅提示词页的两处插件来源角标保留原生悬停，整页重画和就地改属性走同一规则。
  function stripPageTip(page, el){
    if(page === "prompt" && el.classList &&
       (el.classList.contains("pm-plugin-desc") || el.classList.contains("pp-format-source"))) return;
    el.removeAttribute("title");
  }
  function stripTips(root){
    if(!root || !root.querySelectorAll) return;
    var page = root.getAttribute("data-page"), list = root.querySelectorAll("[title]");
    for(var i = 0; i < list.length; i++) stripPageTip(page, list[i]);
  }
  function stripNoTipPages(){
    Array.prototype.forEach.call(document.querySelectorAll("#settings .setgrp[data-page]"), function(el){
      if(NOTIP_PAGES[el.getAttribute("data-page")]) stripTips(el);
    });
  }
  var notipObs = null;
  function watchNoTip(){
    if(notipObs || typeof MutationObserver !== "function") return;
    var host = document.getElementById("settings");
    if(!host) return;
    notipObs = new MutationObserver(function(recs){
      var all = false;
      for(var i = 0; i < recs.length; i++){
        var rec = recs[i], t = rec.target;
        if(!t || t.nodeType !== 1) continue;
        // 就地改 title（字数、自定义小标这些）走属性记录，直接摘掉；摘掉本身也会再来一条
        // 记录，那时 hasAttribute 已经是 false，跳过，不会来回打转。
        if(rec.type === "attributes"){
          if(!t.hasAttribute("title") || !t.closest) continue;
          var ab = t.closest(".setgrp[data-page]");
          if(ab && NOTIP_PAGES[ab.getAttribute("data-page")]) stripPageTip(ab.getAttribute("data-page"), t);
          continue;
        }
        if(t === host){ all = true; continue; }
        var box = t.closest ? t.closest(".setgrp[data-page]") : null;
        if(box && NOTIP_PAGES[box.getAttribute("data-page")]) stripTips(box);
      }
      if(all) stripNoTipPages();
    });
    notipObs.observe(host, { childList: true, subtree: true, attributes: true, attributeFilter: ["title"] });
  }
  function applyPage(animate){
    // 切到提示词页（含程序化恢复页签）时，把不属于这一侧的 scopeSid 拨回该页全局。
    var scopeFixed = ppNormalizeScopeForPage(curPage);
    // 用户 m14129 第 1 条：提示词页去掉底部 56px 留白，整页不再产生可恢复的滚动位置。
    document.body.classList.toggle("pg-prompt", ppIsPromptPage(curPage));
    var shown = [];
    Array.prototype.forEach.call(document.querySelectorAll("#settings .setgrp[data-page]"), function(el){
      // data-page-alt 列出共用同一块 DOM 的其它页签（私聊提示词 prompt_dm）。
      var alts = String(el.getAttribute("data-page-alt") || "").split(/\s+/);
      var on = el.getAttribute("data-page") === curPage || alts.indexOf(curPage) >= 0;
      var display = on ? "" : "none";
      if(el.style.display !== display) el.style.display = display;
      if(on) shown.push(el);
    });
    // v3.67（用户 m20117 第 7 条）：价目页跟「对哪个群生效」无关，卡片条在那页收起来。
    var cd = document.getElementById("set-cards");
    if(cd) cd.style.display = (curPage === "pricing") ? "none" : "";
    // v3.26（用户 m46693 ①）：换页内容淡入。
    // v3.52（用户 m07864 第 5 条）：删掉 ``void shown[0].offsetWidth``。这行是「强制同步
    // 重排整页」——切页时浏览器必须把刚显示出来的几百行全部量一遍，正是点页签会顿一下
    // 的来源；而元素从 display:none 变成可见时 CSS 动画本来就会重播，这行纯属多余。
    if(animate && shown.length){
      shown.forEach(function(el){ el.classList.remove("pgin"); });
      shown.forEach(function(el){ el.classList.add("pgin"); });
    }else{
      shown.forEach(function(el){ el.classList.remove("pgin"); });
    }
    // 作用域被拨回时立刻把卡片条高亮挪到「全局」，不等配置回包。
    if(scopeFixed && typeof renderScopeOptions === "function") renderScopeOptions();
    if(ppIsPromptPage(curPage)) ppAutoPreview();
    // 用户 m10962：这三页的悬浮提示在渲染后统一摘掉（见上面的 NOTIP_PAGES）。
    watchNoTip();
    // 隐藏页量出来的宽度无效；等真正打开该页才量。
    shown.forEach(silentFitNotes);
  }

  // 用户 m01874：把「模型没配」的红点画到三处——页签、提示词页的子页签、具体那一行。
  // 每次重画都先清干净，配置补上后红点要能自己消失。
  function paintModelDots(){
    Array.prototype.forEach.call(document.querySelectorAll(".mdot"), function(n){
      if(n.parentNode) n.parentNode.removeChild(n);
    });
    Array.prototype.forEach.call(document.querySelectorAll(".mdneed"), function(n){ n.classList.remove("mdneed"); });
    var list = modelMissing();
    if(!list || !list.length) return;
    var box = document.getElementById("settings");
    var pages = {};
    list.forEach(function(it){
      var k = String(it.key || "");
      if(!k) return;
      var found = false;
      if(box){
        var ctl = box.querySelector("[data-k='" + k + "']");
        if(ctl && ctl.closest){
          var row = ctl.closest(".drow");
          if(row){
            found = true;
            row.classList.add("mdneed");
            var lb = row.querySelector(".dlb");
            if(lb && it.hint) lb.setAttribute("title", it.hint);
          }
        }
      }
      // 找不到那一行就不亮页签：点进去是空的，比不提示更糟
      if(!found) return;
      pages[String(it.page || "")] = 1;
      // 提示词页是子页签结构，缺的那个模型在别的子页里，子页签也得亮
      if(it.pane){
        var tab = box.querySelector(".pp-tab[data-pp='" + it.pane + "']");
        if(tab) tab.insertAdjacentHTML("beforeend", "<span class='mdot'></span>");
      }
    });
    // 模型设置卡在两页提示词共用同一套全局配置：缺模型时两页页签都要亮红点。
    if(pages.prompt) pages.prompt_dm = 1;
    var tabs = document.getElementById("set-tabs");
    if(!tabs) return;
    Array.prototype.forEach.call(tabs.querySelectorAll("button[data-page]"), function(b){
      if(pages[b.getAttribute("data-page")]) b.insertAdjacentHTML("beforeend", "<span class='mdot'></span>");
    });
  }

  function renderTabs(){
    var box = document.getElementById("set-tabs");
    if(!box) return;
    var has = {};
    Array.prototype.forEach.call(document.querySelectorAll("#settings .setgrp[data-page]"), function(el){
      var pg = el.getAttribute("data-page");
      if(pg) has[pg] = 1;
      String(el.getAttribute("data-page-alt") || "").split(/\s+/).forEach(function(alt){
        if(alt) has[alt] = 1;
      });
    });
    var list = PAGES.filter(function(p){ return has[p.id]; });
    if(!list.length){ box.innerHTML = ""; return; }
    if(!list.some(function(p){ return p.id === curPage; })) curPage = list[0].id;
    rememberPage();
    box.innerHTML = list.map(function(p){
      return "<button data-page='" + p.id + "'" + (p.id === curPage ? " class='on'" : "") + ">" + esc(p.t) + "</button>";
    }).join("");
    applyPage(false);
    stripNoTipPages();
    paintModelDots();
  }

  // 用户 m04756：刷新时只拉当前页要的数据。以前一进页面就把价目、分布、缓存账本、短语清单、
  // 黑名单全拉一遍，服务端串行处理，提示词页自己的 /prompt-layout 排在队尾要等 600ms 才回来。
  // 现在按页懒加载：切到哪页再补哪页；作用范围变了由 loadSettings 带 force 重取。
  var pageDataDone = {};
  // G1：用户 m04756 的「只拉当前页」还不够——这里原先用 _idlePrefetchQueue 在空闲时把
  // 其余 6 个页签全预取一遍。服务端串行处理请求，连续切页时新页的 /prompt-layout 只能排在
  // 旧页五六个请求后面，越切越卡。现在彻底删掉扇出：只加载当前页（pageDataDone 记缓存，
  // 切回来不重复拉），切到哪页再补哪页。
  function loadPageData(page, force){
    page = page || curPage;
    if(!force && pageDataDone[page]) return;
    pageDataDone[page] = 1;
    if(page === "trigger"){ loadHours(); loadBandStats(); return; }
    else if(page === "window"){ loadPhraseBlock(); return; }
    else if(page === "log"){ loadCacheStats(); return; }
    else if(page === "blacklist"){ ublkLoad(); return; }
    else if(page === "pricing"){ loadPricing(); return; }
    else if(ppIsPromptPage(page)){ loadDecisionOptions(); loadJevOptions(); return; }
  }

  function loadSettings(){
    if(dirty) return;
    var requestedSid = String(scopeSid || ""), requestedScopeVersion = saveScopeVersion, requestedEditVersion = saveEditVersion;
    // 缓存记录页签的作用范围跟页面顶部那个选择器是同一个东西：换会话时把覆盖缓存一起清掉，
    // 等 loadCacheStats -> mountCacheBlock 拿着新 sid 重新拉。
    cacheScopeSid = scopeSid || "";
    cacheScopeOv = null;
    cacheScopeErr = "";
    cacheScopeLoading = false;
    // v3.68（用户 m20632 第 4 条后半）：不再清 cacheStatsData——切作用范围时旧表格原地留着，
    // 等新数据回来替换，避免先闪一下「读取中…」。
    // 用户 m10096：字段定义改由插件自己的 /ui-schema 给——框架抽屉已经置空，
    // /config 返回的 schema 恒为空，再按它画页面会整页空白。
    var tasks = [get(CORE + "/config"), get(API + "/ui-schema")];
    // 全局模式也要拿一次：上下限（bounds）只在 /overrides 里给
    tasks.push(get(API + "/overrides" + (scopeSid ? "?sid=" + encodeURIComponent(scopeSid) : "")));
    // 用户 m09851：窗口页「图片」组要显示框架那边的图片压缩四项（存在 system_config.json），
    // 顺手跟配置一起拉；拉不到就留 null，那一组会显示「读取框架配置失败」。
    tasks.push(get("/api/configuration").catch(function(){ return null; }));
    // 用户 m01874：模型没配的红点跟配置一起拉，表单画完就能标上。
    tasks.push(get(API + "/model-check" + (scopeSid ? "?sid=" + encodeURIComponent(scopeSid) : "")).catch(function(){ return null; }));
    Promise.all(tasks).then(function(res){
      if(requestedScopeVersion !== saveScopeVersion || requestedEditVersion !== saveEditVersion || requestedSid !== String(scopeSid || "") || dirty) return;
      var d = res[0] || {};
      var ov = res[2];
      var coreCfg = (res[3] && res[3].configuration) || null;
      MODEL_MISSING = (res[4] && res[4].missing) || [];
      if(coreCfg){
        coreImgCache = (coreCfg.bot_config && coreCfg.bot_config.image_compression) || {};
      }
      coreImgTried = true;
      schemaCache = (res[1] && res[1].schema) || d.schema || {};
      cacheDefCfg = fillSchemaDefaults(d.config || {});
      var sub = document.getElementById("set-sub");
      if(scopeSid && ov && ov.ok){
        scopeKeys = ov.keys || [];
        configCache = fillSchemaDefaults(ov.effective || {});
        overrideCache = ov.override || {};
        globalCache = ov.global || {};
        boundsCache = ov.bounds || {};
        dmDefaultsCache = ov.dm_defaults || {};
        var n = Object.keys(ov.override || {}).length;
        setSub(sidLabel(scopeSid) + " · 已覆盖 " + n + " 项 · 其余跟随全局（保存立即生效，不用重载）");
        document.getElementById("btn-reset").style.display = "";
      } else {
        scopeKeys = [];
        overrideCache = {};
        globalCache = {};
        dmDefaultsCache = (ov && ov.dm_defaults) || {};
        boundsCache = (ov && ov.bounds) || {};
        configCache = cacheDefCfg;
        setSub(Object.keys(schemaCache).length + " 项 · 改完自动保存（会热重载插件）");
        document.getElementById("btn-reset").style.display = "none";
      }
      renderSettings();
    dcRefresh();
      if(!scopeSid) cachePut("set", {schema: schemaCache, config: configCache, bounds: boundsCache, coreImg: coreImgCache});
      releaseBoot();
      // 用户 m04756：只拉当前页要的数据，别的页切过去再补；作用范围变了要按新 sid 重取。
      loadPageData(curPage, true);
      // 体检条不挡首屏：等当前页的请求先发出去再补。
      setTimeout(checkConfig, 0);
    }).catch(function(e){
      if(requestedScopeVersion !== saveScopeVersion || requestedEditVersion !== saveEditVersion || requestedSid !== String(scopeSid || "") || dirty) return;
      lastSettingsSig = "";   // 这行绕过了 renderSettings，签名要作废，否则下次同 HTML 会被跳过
      document.getElementById("settings").innerHTML = '<div class="empty">读取配置失败：' + esc(e.message) + "</div>";
    });
  }

  function scheduleSave(){
    saveEditVersion += 1;
    lastEditAt = Date.now();
    if(saving) saveAgain = true;
    var msg = document.getElementById("set-msg");
    if(msg) msg.textContent = "修改中…";
    if(saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(function(){ saveTimer = null; saveSettings(); }, 700);
  }

  // v3.71（用户 m23596 第 4 条）：模式开关这种「改一下就离开」的操作不能走 700ms 防抖——
  // 用户拨完曲线开关马上点回首页，防抖还没到点页面就走了，PUT 根本没发出去，
  // 回来一看开关又弹回原样（就是这个 bug）。所以这类离散动作立刻保存。
  function saveNow(){
    saveEditVersion += 1;
    if(saveTimer){ clearTimeout(saveTimer); saveTimer = null; }
    return saveSettings();
  }

  // v3.71（用户 m23596 第 4 条）：离开页面前把还没提交的那次保存补发出去。
  // keepalive 让请求在页面跳转/关闭之后继续跑完；补发成功就不拦用户离开。
  // 补的是 PUT /config（全局）或 POST /overrides（单群覆盖），reload 交给首页那边的待办标记。
  function resetPageDefaults(){
    if(!schemaCache || !configCache) return { done: 0, changed: [], saved: null };
    var list = pageKeyList(), done = 0, changed = [];
    list.forEach(function(k){
      var f = schemaCache[k];
      if(!f || f.default === undefined || f.default === null) return;
      // LOCKED（window_enabled）这类恒开项不跟着默认值走，免得点一下把它关掉
      if(LOCKED[k]) return;
      // 会话模式下不在白名单里的键是全局项（页面上也置灰），这一页恢复默认不该动它
      if(scopeSid && scopeKeys && scopeKeys.indexOf(k) < 0) return;
      var def;
      try{ def = JSON.parse(JSON.stringify(f.default)); }
      catch(e){ def = f.default; }
      var before = pageValOf(k);
      configCache[k] = def;
      if(scopeSid){
        // 会话覆盖也要跟着改：缓存表读的是 /overrides 快照，只改 configCache 的话
        // 重画出来还是旧值，提交回去后端又把「等于全局值」的项丢掉，点了等于没点。
        if(overrideCache) overrideCache[k] = def;
        if(cacheScopeOv){
          if(!cacheScopeOv.override) cacheScopeOv.override = {};
          cacheScopeOv.override[k] = def;
          if(cacheScopeOv.effective) cacheScopeOv.effective[k] = def;
        }
      }
      done += 1;
      if(!pageValSame(before, def)) changed.push({ k: k, from: before, to: def });
    });
    if(!done) return { done: 0, changed: [], saved: null };
    renderSettings(true);   // 表单按新值重画，免得控件还显示旧值（用户可能刚在输入框里改过，必须强制写）
    dirty = true;
    var saved = saveNow();   // 同其它离散编辑一起登记版本，再走原自动保存
    // 保存完按后端真值再画一次：等于全局值的项后端不会存，别在表格上留一个假的「单独」胶囊
    if(scopeSid && saved && saved.then){
      saved.then(function(){ if(cacheScopeSid) loadCacheScope(); });
    }
    return { done: done, changed: changed, saved: saved };
  }

  // 最近一次「用户改了一项」的时刻。热重载会清空内存里的窗口，所以不能每改一项
  // 就重载一次（审查报告）：先等手停下来，再一次性重载。
  function saveSettings(){
    lastEditAt = Date.now();
    if(saving){ saveAgain = true; return; }
    if(saveTimer){ clearTimeout(saveTimer); saveTimer = null; }
    // 一次请求只确认它实际提交的快照；不能在回包时重新收集表单冒充已保存。
    var sid = String(scopeSid || ""), scopeVersion = saveScopeVersion, editVersion = saveEditVersion;
    var values = JSON.parse(JSON.stringify(collectSettings()));
    var promptRefEpoch = PP_REF_DIRTY[sid] || 0;
    function currentScope(){ return scopeVersion === saveScopeVersion && sid === String(scopeSid || ""); }
    saving = true;
    saveAgain = false;
    dirty = true;
    var msg = document.getElementById("set-msg");
    if(msg) msg.textContent = "保存中…";
    var request;
    if(sid){
      request = saveOverrides(sid, values);
    }else{
      request = mdFetch(CORE + "/config", {
        method: "PUT", credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({config: values})
      }).then(function(r){
        if(!r.ok) throw new Error("HTTP " + r.status);
        // 连续全局编辑只在最后一次配置稳定后重载；切走的旧请求不操作新表单。
        return waitQuiet(1200).then(function(){
          if(currentScope() && saveAgain) return null;
          return mdFetch(CORE + "/reload", {method: "POST", credentials: "same-origin"});
        });
      }).then(function(r){
        if(r && !r.ok) throw new Error("重载失败 HTTP " + r.status);
        return null;
      });
    }
    return request.then(function(d){
      if(!currentScope() || editVersion !== saveEditVersion || saveAgain) return;
      saveAckVersion = editVersion;
      dirty = false;
      if(sid){
        overrideCache = d.override || {};
        if(typeof paintOwnRows === "function") paintOwnRows();
        var n = Object.keys(overrideCache).length;
        var base = n ? ("已自动保存 " + n + " 项覆盖（立即生效）") : "已恢复跟随全局";
        if(msg) msg.textContent = resetNote ? (resetNote + " · " + base) : base;
        if(resetNote) clearResetNoteSoon();
        setSub(sidLabel(sid) + " · 已覆盖 " + n + " 项 · 其余跟随全局（改完自动保存，不用重载）");
      }else{
        configCache = values;
        if(typeof paintOwnRows === "function") paintOwnRows();
        if(msg) msg.textContent = resetNote ? (resetNote + " · 已自动保存") : "已自动保存";
        if(resetNote) clearResetNoteSoon();
      }
      // 切回动态模式或改段后，旧统计没有新配置下的调参值，等保存成功再取。
      if(bandStatsAfterSave === sid){
        bandStatsAfterSave = null;
        if(document.getElementById("bd-chart") && trgVal() === "adaptive") loadBandStats();
      }
      checkConfig();
      // 用户 m01874：刚配好的模型要能把红点消掉，保存完重新问一次后端。
      loadModelCheck().then(paintModelDots);
      ppReferencesSaved(sid, promptRefEpoch);
    }).catch(function(e){
      if(!currentScope()) return;
      dirty = true;
      if(msg) msg.textContent = "自动保存失败：" + ((e && e.message) || String(e));
    }).then(function(){
      // 成功/HTTP失败/业务失败/网络失败共用收尾；仅补发真正存在的新编辑。
      saving = false;
      if(saveAgain){ saveAgain = false; if(dirty) saveSettings(); }
    });
  }

  async function resetOverrides(){
    if(!scopeSid) return;
    if(!(await mdConfirm("让 " + sidLabel(scopeSid) + " 恢复跟随全局设置？", {danger:true, ok:"恢复"}))) return;
    mdFetch(API + "/overrides?sid=" + encodeURIComponent(scopeSid) + "&values=", {
      method: "POST", credentials: "same-origin"
    }).then(function(r){ return r.json(); }).then(function(d){
      dirty = false;
      document.getElementById("set-msg").textContent = "已恢复跟随全局";
      loadSettings();
      checkConfig();
    }).catch(function(e){
      document.getElementById("set-msg").textContent = "恢复失败：" + e.message;
    });
  }

  function renderHidden(items){
    var panel = document.getElementById("hidden-panel");
    var box = document.getElementById("hidden-list");
    // 用户 m08902 第 6 条：「会话管理」页删掉后这两个元素也不在了，
    // 再往下 panel.setAttribute 会抛错（被 loadHidden 的 catch 吞掉，页面看不出问题）。
    if(!panel || !box) return;
    if(!items || !items.length){ panel.setAttribute("data-has", "0"); renderTabs(); return; }
    panel.setAttribute("data-has", "1");
    var html = "<div class='tbl'><table><thead><tr><th>会话</th><th>sid</th><th></th></tr></thead><tbody>";
    items.forEach(function(sid){
      var _p = String(sid).split(":");
      html += "<tr><td>" + esc(_p.length >= 2 ? _p[_p.length-1] : sid) + "</td>";
      html += "<td class='mono'>" + esc(sid) + "</td>";
      html += "<td><button class='mini' data-show='" + esc(sid) + "'>恢复</button></td></tr>";
    });
    html += "</tbody></table></div>";
    box.innerHTML = html;
    renderTabs();
  }

  function loadHidden(force){
    getOverview(force).then(function(d){ renderHidden(d.hidden || []); }).catch(function(){});
  }

  document.getElementById("set-tabs").addEventListener("click", async function(e){
    var b = e.target && e.target.closest ? e.target.closest("button[data-page]") : null;
    if(!b) return;
    var nextPage = b.getAttribute("data-page") || "";
    if(!nextPage) return;
    // 切到提示词页（群聊 / 私聊）时，如果当前选中的会话属于另一侧（例如在私聊会话上
    // 点「群聊提示词」，或在群聊会话上点「私聊提示词」），先按旧作用域把没存完的普通
    // 设置补发保存，再把 scopeSid 拨回该页的「全局」；随后按新作用域重取配置。
    var scopeReset = !ppScopeAllowedOnPage(scopeSid, nextPage);
    if(scopeReset && dirty){
      try{ await saveNow(); }catch(err){}
      if(dirty) return;   // 旧作用域没存成功：留在原页，改动和失败提示都还在
    }
    curPage = nextPage;
    var scopeChanged = ppNormalizeScopeForPage(curPage);
    if(scopeChanged){
      settingsScopeChanged();
      cacheScopeSid = scopeSid || "";
      dirty = false;
      var topMsg = document.getElementById("set-msg");
      if(topMsg) topMsg.textContent = "";
    }
    rememberPage();
    Array.prototype.forEach.call(document.querySelectorAll("#set-tabs button"), function(x){
      x.classList.toggle("on", x === b);
    });
    applyPage(true);
    renderScopeOptions();
    if(scopeChanged) loadSettings(); else loadPageData(curPage);
    // 吸顶页签允许在页面中部换页；留在原滚动位置会停在新页面中段，看着像跳了一下。
    if((window.scrollY || window.pageYOffset || 0) > 4) window.scrollTo(0, 0);
  });

  // 用户 m08123：JEV 自定义接口的密钥——单独一个接口存，不走配置自动保存。
  document.getElementById("settings").addEventListener("click", function(e){
    // 用户 m3096 追加：折叠开关在左栏工具条上，按钮自己带卡片 id。
    var mch = (e.target && e.target.closest) ? e.target.closest("[data-mc-toggle]") : null;
    if(mch){
      var mcid = mch.getAttribute("data-mc-toggle") || "";
      var mcard = mcid ? document.getElementById(mcid) : null;
      if(mcard){
        var mclosed = mcard.classList.toggle("mc-collapsed");
        if(mcid) MC_OPEN[mcid] = !mclosed;
        mch.setAttribute("aria-expanded", mclosed ? "false" : "true");
        // 提示词页会摘掉所有 title（用户 m10962），状态说明改挂 aria-label。
        mch.setAttribute("aria-label", mclosed ? "展开模型设置" : "收起模型设置");
        // 用户 m01754：按钮上直接写出「折叠 / 展开」，不用悬浮也知道现在是什么状态。
        var mst = mch.querySelector(".pp-mc-st");
        if(mst) mst.textContent = mclosed ? "折叠" : "展开";
        // 展开后标签列宽才量得准（--dlbw 只在可见时有效）。
        if(typeof ppSyncPairLabel === "function") ppSyncPairLabel();
      }
      return;
    }
    // 用户 m06705：设置页里的引导气泡（data-goto）点一下切到对应页签。
    var go = (e.target && e.target.closest) ? e.target.closest("[data-goto]") : null;
    if(go){
      var gtb = document.querySelector("#set-tabs button[data-page='" + go.getAttribute("data-goto") + "']");
      if(gtb) gtb.click();
      return;
    }
    var getter = (e.target && e.target.closest) ? e.target.closest("[data-jev-get]") : null;
    if(getter){ jevFetchModels(); return; }
    // 用户 m09981：往右那一列的小页签 1 2 3 … +，以及删除当前页。
    var tab = (e.target && e.target.closest) ? e.target.closest("[data-jev-page]") : null;
    if(tab){ jevPickPage(tab.getAttribute("data-jev-page")); return; }
    var add = (e.target && e.target.closest) ? e.target.closest("[data-jev-pageadd]") : null;
    if(add){ jevAddPage(); return; }
    var del = (e.target && e.target.closest) ? e.target.closest("[data-jev-pagedel]") : null;
    if(del){ var pgDel = jevPage(); mdConfirm("删掉第 " + String(pgDel.id || "1") + " 页？", {title:"删除这一页", danger:true, ok:"删除"}).then(function(ok){ if(ok && pgDel === jevPage()) jevDelPage(); }); return; }
    // 用户 m01978 第 3 条：点「填入API」那一行的名字改名。
    var ren = (e.target && e.target.closest) ? e.target.closest("[data-jev-rename]") : null;
    if(ren){ jevRenamePage(); return; }
    // 点清单里的模型名 = 填进输入框，并写回当前这一页。
    var mitem = (e.target && e.target.closest) ? e.target.closest("[data-jev-model]") : null;
    if(mitem){
      var minp = document.getElementById("jev-apimodel");
      if(minp){
        minp.value = String(mitem.getAttribute("data-jev-model") || "");
        var pgPick = jevPage();
        pgPick.model = minp.value;
        jevSavePages();
        jevRefresh();
      }
      jevShowModelList(false);
      return;
    }
    if(!(e.target && e.target.closest && e.target.closest(".jev-combo"))) jevShowModelList(false);
    var btn = (e.target && e.target.closest) ? e.target.closest("[data-jev-key]") : null;
    if(!btn) return;
    var act = btn.getAttribute("data-jev-key");
    var inp = document.getElementById("jev-key");
    var note = document.getElementById("jev-key-note");
    var pgKey = jevPage();
    var key = (act === "save" && inp) ? String(inp.value || "").trim() : "";
    if(act === "save" && !key){
      if(note) note.textContent = "先填密钥再保存。";
      return;
    }
    function doKeyPost(){
      if(pgKey !== jevPage()) return;
      if(note) note.textContent = act === "save" ? "保存中…" : "清除中…";
      mdFetch(API + "/jev-key", {
      method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({api_key: key, api_base: String(pgKey.base || ""), id: String(pgKey.id || "1")})
    }).then(function(r){ return r.json().catch(function(){ return {}; }); })
      .then(function(d){
        if(pgKey !== jevPage()) return;
        if(!d || !d.ok){
          if(note) note.textContent = "失败：" + String((d && d.error) || "未知错误");
          return;
        }
        if(inp) inp.value = "";
        pgKey.api_key_set = !!d.api_key_set;
        pgKey.api_key_masked = String(d.masked || "");
        if(JEVOPT && JEVOPT.config){
          JEVOPT.config.api_key_set = !!d.api_key_set;
          JEVOPT.config.api_key_masked = String(d.masked || "");
        }
        jevRerenderCard();
      })
      .catch(function(err){
        if(note) note.textContent = "失败：" + String((err && err.message) || err);
      });
    }
    if(act === "clear"){
      mdConfirm("清除第 " + String(pgKey.id || "1") + " 页已保存的密钥？", {title:"清除密钥", danger:true, ok:"清除"}).then(function(ok){ if(ok) doKeyPost(); });
      return;
    }
    doKeyPost();
  });

  // 用户 m08755 第 4 条：接口地址边打字边显示真正要打的 URL。
  // 以前那一行读的是已保存的配置，填了阿里地址还照旧显示 typesafe。
  document.getElementById("settings").addEventListener("input", function(e){
    // 用户 m09981：边打字边更新当前这一页（地址实时显示，模型名先记在内存里，change 时存盘）。
    if(e.target && e.target.id === "jev-base"){
      jevPage().base = String(e.target.value || "");
      jevPaintEndpoint();
    }
  });
  // 点进模型名输入框就把清单摊开（「获取」已经拉到过的话）。
  document.getElementById("settings").addEventListener("focusin", function(e){
    if(e.target && e.target.id === "jev-apimodel"){
      jevPaintModelList();
      jevShowModelList(true);
    }
  });

  // 用户 2026-11-06：转发消息处理三列互斥，点哪个存哪个（离散动作，立刻保存）。
  document.getElementById("settings").addEventListener("click", function(e){
    var b = e.target && e.target.closest ? e.target.closest("[data-fwdmode]") : null;
    if(!b) return;
    var v = b.getAttribute("data-fwdmode");
    // 用户 m30204：点已经选中的那一项不该再存一次——按钮上的 .on 就是当前值。
    if(b.classList.contains("on")) return;
    if(!configCache) configCache = {};
    configCache["forward_mode"] = v;
    var box = b.parentNode;
    if(box && box.querySelectorAll){
      [].slice.call(box.querySelectorAll("[data-fwdmode]")).forEach(function(x){
        if(x === b) x.classList.add("on"); else x.classList.remove("on");
      });
    }
    // 说明跟着选中项走，不用把三句都铺在行里。
    var row = b.closest ? b.closest("[data-row]") : null;
    if(row){
      var ds = row.querySelector("[data-fwddesc]");
      if(ds) ds.textContent = fwdModeDesc(v);
      var nm = row.querySelector(".nm");
      if(nm) nm.setAttribute("title", fwdModeDesc(v));
    }
    dirty = true;
    saveNow();
  });
  // 用户 m27095：动图三档也是分段按钮，点哪个存哪个——三个键一次写全，
  // 后端 _gif_mode 按 九帧 → 原图 → 首帧 的顺序取第一个 true，所以只留选中的那个为 true。
  document.getElementById("settings").addEventListener("click", function(e){
    var b = e.target && e.target.closest ? e.target.closest("[data-gifmode]") : null;
    if(!b) return;
    var v = b.getAttribute("data-gifmode");
    // 用户 m30204：点已经选中的那一项不该再存一次——按钮上的 .on 就是当前值。
    if(b.classList.contains("on")) return;
    if(!configCache) configCache = {};
    GIF_MODES.forEach(function(o){ configCache[o.k] = (o.v === v); });
    var box = b.parentNode;
    if(box && box.querySelectorAll){
      [].slice.call(box.querySelectorAll("[data-gifmode]")).forEach(function(x){
        if(x === b) x.classList.add("on"); else x.classList.remove("on");
      });
    }
    // 说明跟着选中项走，不用把三句都铺在行里。
    var row = b.closest ? b.closest("[data-row]") : null;
    if(row){
      var ds = row.querySelector("[data-gifdesc]");
      if(ds) ds.textContent = gifModeDesc(v);
    }
    dirty = true;
    saveNow();
  });
  // 用户 m30656：拼图帧数也是分段按钮，点哪个存哪个。
  document.getElementById("settings").addEventListener("click", function(e){
    var b = e.target && e.target.closest ? e.target.closest("[data-gifframes]") : null;
    if(!b) return;
    var v = parseInt(b.getAttribute("data-gifframes"), 10);
    // 用户 m30204：点已经选中的那一项不该再存一次——按钮上的 .on 就是当前值。
    if(b.classList.contains("on")) return;
    // 用户 m13967：0 是「自动」档，不能被 || 9 吃掉
    if(!isFinite(v) || v < 0) v = 9;
    if(!configCache) configCache = {};
    configCache["gif_frames"] = v;
    var box = b.parentNode;
    if(box && box.querySelectorAll){
      [].slice.call(box.querySelectorAll("[data-gifframes]")).forEach(function(x){
        if(x === b) x.classList.add("on"); else x.classList.remove("on");
      });
    }
    gifFramesPaint();
    dirty = true;
    saveNow();
  });
  // 用户 m31535：单帧边长也是分段按钮，点哪个存哪个；拼图尺寸和 token 估算跟着变。
  document.getElementById("settings").addEventListener("click", function(e){
    var b = e.target && e.target.closest ? e.target.closest("[data-giftile]") : null;
    if(!b) return;
    var v = parseInt(b.getAttribute("data-giftile"), 10) || 256;
    // 用户 m30204：点已经选中的那一项不该再存一次——按钮上的 .on 就是当前值。
    if(b.classList.contains("on")) return;
    if(!configCache) configCache = {};
    configCache["gif_tile"] = v;
    var box = b.parentNode;
    if(box && box.querySelectorAll){
      [].slice.call(box.querySelectorAll("[data-giftile]")).forEach(function(x){
        if(x === b) x.classList.add("on"); else x.classList.remove("on");
      });
    }
    gifTilePaint();
    gifFramesPaint();
    dirty = true;
    saveNow();
  });
  // 用户 m24259（G21 / G22）：动图「效果预览」面板——展开收起、下载示例、换图、恢复、放大。
  // 这些都不改配置，所以不走 saveNow；换图只动插件数据目录里的那一份副本。
  // 用户 m05556：预览改成挂 body 的居中弹层，点击委托要挂 document，挂在 #settings 上收不到弹层里的点击。
  document.addEventListener("click", function(e){
    var t = e.target;
    if(!t || !t.closest) return;
    if(t.closest("[data-gifpv-toggle]")){ gifPvToggle(); return; }
    if(t.closest("[data-gifpv-close]")){ gifPvToggle(false); return; }
    if(t.closest("[data-gifpv-download]")){ gifPvDownload(); return; }
    var pick = t.closest("[data-gifpv-pick]");
    if(pick){
      var n1 = pick.getAttribute("data-gifpv-pick");
      var f1 = document.querySelector("[data-gifpv-file='" + n1 + "']");
      if(f1) f1.click();
      return;
    }
    var rst = t.closest("[data-gifpv-reset]");
    if(rst){ gifPvReset(rst.getAttribute("data-gifpv-reset")); return; }
    var zm = t.closest("[data-gifpv-zoom]");
    if(zm){
      var parts = String(zm.getAttribute("data-gifpv-zoom") || "").split(":");
      if(parts.length === 2) gifPvZoom(parts[0], parts[1]);
      return;
    }
  });
  document.addEventListener("change", function(e){
    var t = e.target;
    if(!t || !t.getAttribute) return;
    var n = t.getAttribute("data-gifpv-file");
    if(!n) return;
    var f = (t.files && t.files[0]) || null;
    if(f) gifPvUpload(n, f);
    t.value = "";
  });
  // 用户 m07418：黑名单页两个清单都是页内胶囊——短语的 + / ×、用户黑名单的 + / × 与手动拉黑，
  // 全部就地改：短语走隐藏 input + 自动保存，用户黑名单直接打接口（立刻生效）。
  document.getElementById("settings").addEventListener("click", function(e){
    var t = e.target;
    if(!t || !t.getAttribute) return;
    // 短语：+ 开输入框 / × 删一枚
    if(t.getAttribute("data-padd")){
      var boxP = t.parentNode, inpP = boxP && boxP.querySelector(".blk-in");
      if(inpP){ inpP.hidden = false; t.hidden = true; try{ inpP.focus(); }catch(err){} }
      return;
    }
    if(t.getAttribute("data-pdel")){
      var chipP = t.parentNode;
      var wordP = (chipP && chipP.classList.contains("chip")) ? phraseChipText(chipP) : "";
      if(!wordP) return;
      // 用户 m07715：单群 / 私聊删全局条目＝只对本会话解除，后端返回的 unblock_items 会把它画成灰的
      phrasePost(phraseQs("&text=" + encodeURIComponent(wordP) + "&action=remove"))
        .catch(function(){ /* 静默：接口报错就保持原样 */ });
      return;
    }
    // 用户 m07715：灰胶囊（全局拉黑、本会话已解除）点一下恢复。
    // 点到的可能是里面的 <em>，所以用 closest 往上找，别只看 e.target。
    var chipOff = t.closest ? t.closest(".chip[data-pun]") : null;
    if(chipOff){
      var wordO = phraseChipText(chipOff);
      if(!wordO) return;
      phrasePost(phraseQs("&text=" + encodeURIComponent(wordO) + "&action=restore"))
        .catch(function(){ /* 静默 */ });
    }
  });
  function bindUserBlacklist(host){
    var dragged = null;
    function selected(){
      var btn = host.querySelector(".ub-pick[aria-pressed='true']");
      return btn && btn.closest(".ub-user");
    }
    function choose(chip, keyboard){
      var prev = selected();
      if(prev) prev.querySelector(".ub-pick").setAttribute("aria-pressed", "false");
      if(chip) chip.querySelector(".ub-pick").setAttribute("aria-pressed", "true");
      var first;
      host.querySelectorAll(".ub-cup").forEach(function(cup){
        var mode = cup.getAttribute("data-ubucket"), btn = cup.querySelector(".ub-drop");
        var ready = !!chip && mode !== chip.getAttribute("data-mode");
        cup.classList.toggle("ub-ready", ready);
        cup.classList.remove("ub-over");
        btn.disabled = !ready;
        btn.textContent = ready ? "放入「" + UBLK_LABEL[mode] + "」" : chip ? "已在此处" : "拖到这里";
        if(ready && !first) first = btn;
      });
      if(keyboard && first) first.focus();
    }
    function place(chip, cup, drop){
      if(!chip || !host.contains(chip) || !cup || ublkSaving) return;
      var mode = cup.getAttribute("data-ubucket");
      var landing, uid = chip.getAttribute("data-uid");
      if(drop && Number.isFinite(drop.clientX) && Number.isFinite(drop.clientY)){
        var rect = cup.querySelector(".chips").getBoundingClientRect();
        landing = {uid:uid, x:drop.clientX - rect.left, y:drop.clientY - rect.top};
      }
      if(mode === chip.getAttribute("data-mode")){
        if(landing && ublkMotion) ublkMotion.land(chip, landing);
        return;
      }
      choose(null);
      return ublkPost("add", uid, chip.getAttribute("data-name"), mode, landing);
    }
    // 捕获在原节点上，浮影放在滚动容器外。跨槽命中取指尖，落点取鱼身中心。
    var grab = null, skipClick = false;
    function cupAt(e){
      var hit = document.elementFromPoint(e.clientX, e.clientY);
      var cup = hit && hit.closest(".ub-cup");
      return cup && host.contains(cup) ? cup : null;
    }
    function finishGrab(drop){
      var g = grab;
      if(!g) return;
      grab = null; ublkCancelGrab = null;
      document.removeEventListener("keydown", cancelKey, true);
      document.removeEventListener("visibilitychange", cancelGrab);
      window.removeEventListener("blur", cancelGrab);
      if(g.anchor.hasPointerCapture(g.id)) g.anchor.releasePointerCapture(g.id);
      g.chip.classList.remove("ub-held");
      skipClick = !drop || !!g.ghost;
      if(!g.ghost) return;
      g.ghost.remove();
      g.chip.classList.remove("ub-taken");
      choose(null);
      if(drop) place(g.chip, cupAt(drop), {
        clientX:drop.clientX - g.x + g.rect.left + g.rect.width / 2,
        clientY:drop.clientY - g.y + g.rect.top + g.rect.height / 2
      });
    }
    function cancelGrab(){ finishGrab(null); }
    function cancelKey(e){
      if(e.key === "Escape"){ e.preventDefault(); cancelGrab(); }
    }
    host.addEventListener("pointerdown", function(e){
      if(grab || !e.isPrimary || e.button !== 0) return;
      skipClick = false;
      var chip = e.target.closest && e.target.closest(".ub-user");
      if(!chip || ublkSaving || chip.hasAttribute("data-urestore") || e.target.closest("[data-udel]")) return;
      // 保留原始点击目标；改抓外层会让部分内核再把一次 click 补发给原按钮。
      try{ e.target.setPointerCapture(e.pointerId); }catch(_e){ return; }
      grab = {chip:chip, anchor:e.target, id:e.pointerId, x:e.clientX, y:e.clientY, rect:chip.getBoundingClientRect()};
      chip.classList.add("ub-held");
      ublkCancelGrab = cancelGrab;
      document.addEventListener("keydown", cancelKey, true);
      document.addEventListener("visibilitychange", cancelGrab);
      window.addEventListener("blur", cancelGrab);
    });
    host.addEventListener("pointermove", function(e){
      var g = grab;
      if(!g || g.id !== e.pointerId) return;
      if(!e.buttons || !host.contains(g.chip) || ublkSaving) return cancelGrab();
      var dx = e.clientX - g.x, dy = e.clientY - g.y;
      if(!g.ghost){
        if(dx * dx + dy * dy < 16) return;
        choose(g.chip);
        g.ghost = g.chip.cloneNode(true);
        g.ghost.classList.add("ub-ghost");
        g.ghost.setAttribute("aria-hidden", "true");
        g.ghost.inert = true;
        g.ghost.style.width = g.rect.width + "px";
        g.ghost.style.height = g.rect.height + "px";
        document.body.appendChild(g.ghost);
        g.chip.classList.add("ub-taken");
      }
      g.ghost.style.transform = "translate3d(" + (g.rect.left + dx) + "px," + (g.rect.top + dy) + "px,0)";
      var cup = cupAt(e);
      host.querySelectorAll(".ub-cup").forEach(function(el){
        el.classList.toggle("ub-over", el === cup && el.classList.contains("ub-ready"));
      });
    });
    host.addEventListener("pointerup", function(e){
      if(grab && grab.id === e.pointerId) finishGrab(e);
    });
    function abortPointer(e){
      if(grab && grab.id === e.pointerId) cancelGrab();
    }
    host.addEventListener("pointercancel", abortPointer);
    host.addEventListener("lostpointercapture", function(e){
      if(grab && e.target === grab.anchor) abortPointer(e);
    });
    host.addEventListener("click", function(e){
      var t = e.target;
      if(grab || (skipClick && e.detail !== 0)){ skipClick = false; return; }
      if(!t.closest || !t.closest("#ublk-editor") || ublkSaving) return;
      if(t.hasAttribute("data-uretry")) return ublkLoad();
      if(t.hasAttribute("data-uadd")){
        choose(null);
        var form = document.getElementById("ublk-form");
        form.hidden = false;
        form.querySelector(".ub-name").focus();
        return;
      }
      if(t.hasAttribute("data-ucancel")) return closeBlkForm(blkFormOf(t));
      if(t.hasAttribute("data-uok")) return ublkCommit();
      var chip = t.closest(".ub-user");
      if(!chip) return place(selected(), t.closest(".ub-cup"));
      var uid = chip.getAttribute("data-uid");
      if(chip.hasAttribute("data-urestore")) return ublkPost("restore", uid);
      if(!t.hasAttribute("data-udel")) return choose(selected() === chip ? null : chip, e.detail === 0);
      var nm = chip.getAttribute("data-name");
      var who = nm ? "「" + nm + "」" : "QQ " + uid;
      var pending = chip.getAttribute("data-mode") === "pending";
      var question = pending ? "从全局待分配列表移除" + who + "？" : scopeSid ?
        "在本会话解除对" + who + "的拉黑？全局名单不动。" : "把" + who + "从全局黑名单里移除？";
      return mdConfirm(question, {title:pending ? "移除待分配用户" : "解除拉黑", ok:pending ? "移除" : "解黑"}).then(function(ok){
        if(ok && host.contains(chip)) return ublkPost("remove", uid);
      });
    });
    host.addEventListener("keydown", function(e){
      if(e.key !== "Escape" || !e.target.closest || !e.target.closest("#ublk-chips")) return;
      var chip = selected();
      if(!chip) return;
      e.preventDefault();
      choose(null);
      chip.querySelector(".ub-pick").focus();
    });
    // 没有 Pointer Events 的旧内核仍使用浏览器原生拖放。
    host.addEventListener("dragstart", function(e){
      var chip = e.target.closest && e.target.closest(".ub-user[draggable]");
      if(!chip) return;
      if(ublkSaving){ e.preventDefault(); return; }
      dragged = chip;
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("application/x-mdp-user", "move");
      choose(chip);
    });
    host.addEventListener("dragover", function(e){
      if(!dragged || !host.contains(dragged) || ublkSaving) return;
      var cup = e.target.closest(".ub-cup.ub-ready");
      if(!cup) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      cup.classList.add("ub-over");
    });
    host.addEventListener("dragleave", function(e){
      var cup = e.target.closest(".ub-cup.ub-over");
      if(cup && !cup.contains(e.relatedTarget)) cup.classList.remove("ub-over");
    });
    host.addEventListener("drop", function(e){
      if(!dragged) return;
      var cup = e.target.closest(".ub-cup.ub-ready");
      if(!cup) return;
      e.preventDefault();
      var chip = dragged;
      dragged = null;
      return place(chip, cup, e);
    });
    host.addEventListener("dragend", function(){
      if(dragged) choose(null);
      dragged = null;
    });
  }
  bindUserBlacklist(document.getElementById("settings"));
  // 短语输入框：回车加一枚、Esc 收起；失焦且没填就收起（跟外号那套一个手感）
  document.getElementById("settings").addEventListener("keydown", function(e){
    var t = e.target;
    if(t && t.classList && (t.classList.contains("ub-name") || t.classList.contains("ub-qq"))){
      if(e.isComposing || ublkSaving) return;
      if(e.key === "Escape"){ e.preventDefault(); closeBlkForm(blkFormOf(t)); return; }
      if(e.key !== "Enter") return;
      e.preventDefault();
      ublkCommit();
      return;
    }
    if(!t || !t.classList || !t.classList.contains("blk-in")) return;
    if(e.key === "Escape"){ e.preventDefault(); closeBlkInput(t); return; }
    if(e.key !== "Enter") return;
    e.preventDefault();
    var v = (t.value || "").trim();
    if(!v) return;
    var boxC = t.parentNode;
    var dup = false;
    Array.prototype.forEach.call(boxC.querySelectorAll(".chip"), function(c){
      if(phraseChipText(c) === v) dup = true;
    });
    if(dup){ closeBlkInput(t); return; }
    closeBlkInput(t);
    // 用户 m07715：单群 / 私聊里点「+」新增也写全局（用户拍板），加完所有群一起生效
    phrasePost(phraseQs("&text=" + encodeURIComponent(v) + "&action=add"))
      .then(function(d){
        if(d && d.ok === false) mdAlert("没加上：" + (d.detail || "接口没返回 ok"));
      })
      .catch(function(err){ mdAlert("没加上：" + (err && err.message ? err.message : err)); });
  });
  document.getElementById("settings").addEventListener("focusout", function(e){
    var t = e.target;
    if(t && t.classList && (t.classList.contains("ub-name") || t.classList.contains("ub-qq"))){
      var frmF = blkFormOf(t);
      setTimeout(function(){
        if(!frmF || !document.body.contains(frmF)) return;
        var ae = document.activeElement;
        if(ae && frmF.contains(ae)) return;
        var n0 = frmF.querySelector(".ub-name"), q0 = frmF.querySelector(".ub-qq");
        if(!((n0 && n0.value) || "").trim() && !((q0 && q0.value) || "").trim()) closeBlkForm(frmF);
      }, 120);
      return;
    }
    if(!t || !t.classList || !t.classList.contains("blk-in")) return;
    setTimeout(function(){ if(!(t.value || "").trim()) closeBlkInput(t); }, 120);
  });
  // v3.92（用户 m00697 第 15 条）：三档开关点哪段切哪段——两个隐藏 input 同步，再派一次 change
  // 走既有的自动保存（wakeMutex 的互斥也挂在那条链上）。
  document.getElementById("settings").addEventListener("click", function(e){
    var seg = (e.target && e.target.closest) ? e.target.closest(".sw3 b") : null;
    if(!seg) return;
    var box = seg.parentNode;
    var v = seg.getAttribute("data-v");
    if(!box || !v) return;
    // 用户 m01445：决策模式没开时「必回」拨不过去。
    if(v === "always" && box.classList.contains("no-must")) return;
    box.setAttribute("data-v", v);
    var k1 = box.getAttribute("data-3k"), k2 = box.getAttribute("data-3a");
    var i1 = box.querySelector("input[data-k='" + k1 + "']");
    var i2 = box.querySelector("input[data-k='" + k2 + "']");
    if(i1) i1.checked = (v === "trigger");
    if(i2) i2.checked = (v === "always");
    if(i1) i1.dispatchEvent(new Event("change", {bubbles: true}));
  });
  // v3.92（用户 m00697 第 1 条）：机器人昵称的框跟着输入内容变宽，文字右对齐。
  document.getElementById("settings").addEventListener("input", function(e){
    var el = e.target;
    if(!el || !el.getAttribute || el.getAttribute("data-k") !== "bot_name") return;
    var s = String(el.value || ""), w = 0;
    for(var i = 0; i < s.length; i++) w += (s.charCodeAt(i) > 255 ? 14 : 7.6);
    el.style.width = Math.max(72, Math.min(200, Math.round(w) + 26)) + "px";
  });
  // ===== 不确定段长条（用户 m16307 图2）=====
  // 拖动只改样式，松手才写回两个 hidden input 并派发 change——走原来的上下限夹紧 + 700ms 防抖存盘。
  function jevSliderCommit(box){
    var lo = parseInt(box.getAttribute("data-lo"), 10) || 0;
    var hi = parseInt(box.getAttribute("data-hi"), 10) || 0;
    [["jev_lower", lo], ["jev_upper", hi]].forEach(function(p){
      var n = box.querySelector("input[data-k='" + p[0] + "']");
      if(!n || n.value === String(p[1])) return;
      n.value = String(p[1]);
      n.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  (function(){
    var drag = null;
    function pctOf(box, clientX){
      var track = box.querySelector(".jev-slider-track");
      if(!track) return null;
      var r = track.getBoundingClientRect();
      if(r.width <= 0) return null;
      var p = Math.round(((clientX - r.left) / r.width) * 100 / 5) * 5;
      return Math.max(0, Math.min(100, p));
    }
    function apply(box, h, pct){
      var lo = parseInt(box.getAttribute("data-lo"), 10) || 0;
      var hi = parseInt(box.getAttribute("data-hi"), 10) || 0;
      if(h === "lo") lo = Math.min(pct, hi); else hi = Math.max(pct, lo);
      jevSliderPaint(box, lo, hi);
    }
    var host = document.getElementById("settings");
    if(!host) return;
    host.addEventListener("pointerdown", function(e){
      var k = (e.target && e.target.closest) ? e.target.closest(".jev-slider-knob") : null;
      if(!k) return;
      var box = k.closest(".jev-slider");
      if(!box) return;
      e.preventDefault();
      k.focus();
      drag = { box: box, h: k.getAttribute("data-h") };
      k.classList.add("dragging");
      try{ k.setPointerCapture(e.pointerId); }catch(_e){}
    });
    document.addEventListener("pointermove", function(e){
      if(!drag) return;
      var p = pctOf(drag.box, e.clientX);
      if(p === null) return;
      apply(drag.box, drag.h, p);
    });
    function endDrag(){
      if(!drag) return;
      var box = drag.box;
      drag = null;
      Array.prototype.forEach.call(box.querySelectorAll(".jev-slider-knob.dragging"), function(n){ n.classList.remove("dragging"); });
      jevSliderCommit(box);
    }
    document.addEventListener("pointerup", endDrag);
    document.addEventListener("pointercancel", endDrag);
    host.addEventListener("keydown", function(e){
      var k = (e.target && e.target.closest) ? e.target.closest(".jev-slider-knob") : null;
      if(!k) return;
      var step = (e.key === "ArrowLeft" || e.key === "ArrowDown") ? -5 : ((e.key === "ArrowRight" || e.key === "ArrowUp") ? 5 : 0);
      if(!step) return;
      var box = k.closest(".jev-slider");
      if(!box) return;
      e.preventDefault();
      var h = k.getAttribute("data-h");
      var cur = parseInt(box.getAttribute(h === "lo" ? "data-lo" : "data-hi"), 10) || 0;
      apply(box, h, Math.max(0, Math.min(100, cur + step)));
      jevSliderCommit(box);
    });
  })();
  document.getElementById("settings").addEventListener("change", function(e){
    // v3.30：伪随机兜底开关变了，用不上的参数行要跟着灰/亮
    var dk0 = (e.target && e.target.getAttribute) ? e.target.getAttribute("data-k") : null;
    // 用户 m19146（2026-12-18）：私聊「回复模式」三行互斥——必回 / 决策 / JEV。
    // 点当前那项不吃掉（保持三选一），切到另一项立刻存盘，颜色跟着刷新。
    var dmAlw = (e.target && e.target.getAttribute) ? e.target.getAttribute("data-dm-always") : null;
    if(dmAlw){
      e.target.checked = true;
      if(scopeSid && cacheSidIsDM(scopeSid) && dmReplySetMode("always")){
        dirty = true;
        saveNow();
      }
      return;
    }
    if((dk0 === "advanced_enabled" || dk0 === "jev_enabled") && scopeSid && cacheSidIsDM(scopeSid)){
      if(!e.target.checked){ e.target.checked = true; return; }
      if(dmReplySetMode(dk0 === "advanced_enabled" ? "decision" : "jev")){
        dirty = true;
        saveNow();
      }
      return;
    }
    if(dk0 && /^(decision|reply|jev)_rotation_(enabled|count)$/.test(dk0)){
      var isCount = dk0.endsWith("_count");
      var next = isCount ? mcCount(e.target.value) : !!e.target.checked;
      if(isCount) e.target.value = String(next);
      if(configCache[dk0] === next) return;
      configCache[dk0] = next;
      dirty = true;
      scheduleSave();
      return;
    }
    // 用户 m15110：动图质量改了，拼图帧数那行的 token 预估要跟着重算（质量越低估得越少）。
    if(dk0 === "gif_quality") gifFramesPaint(undefined, e.target.value);
    // 用户 m09851：窗口页「图片」组里那四项是框架的图片压缩设置（system_config.json），
    // 不在插件配置里，走 data-core 单独存，别混进 collectSettings。
    var coreF = (e.target && e.target.getAttribute) ? e.target.getAttribute("data-core") : null;
    if(coreF){
      var coreV = (e.target.type === "checkbox") ? !!e.target.checked : (parseInt(e.target.value, 10) || 0);
      saveCoreImg(coreF, coreV);
      return;
    }
    // v3.62（用户 m18059）：缓存记录页签里的两处交互，必须在通用 data-k 分支之前拦掉——
    //   1) 顶部「作用范围」下拉：换页面的作用域（等于顶部那个全局/单群选择器）；
    //   2) data-ck 的数字框：选中某个会话时，写的是它自己的覆盖，不能走全局自动保存（会被后端丢掉）。
    if(e.target && e.target.id === "cache-scope"){
      cachePickScope(e.target.value || "");
      return;
    }
    if(dk0 && e.target.getAttribute && e.target.getAttribute("data-ck") === "1" && cacheScopeSid){
      cacheWriteKey(dk0, e.target.value);
      return;
    }
    if(dk0 === "prob_pseudo") refreshDimRows();
    // 用户 m31535：单帧边长改成档位按钮后不再走 change，尺寸估算在点击处理里刷新。
    // 2026-11-08（J）：不确定区间合成一行两个下拉，选完当场把另一头拉回来，
    // 别让下限跑到上限上面去（后端会判错，用户还得自己找哪一头不对）。
    if(dk0 === "jev_lower" || dk0 === "jev_upper"){
      var loSel = document.querySelector("#settings [data-k='jev_lower']");
      var hiSel = document.querySelector("#settings [data-k='jev_upper']");
      if(loSel && hiSel){
        var loV = parseInt(loSel.value, 10), hiV = parseInt(hiSel.value, 10);
        if(!isNaN(loV) && !isNaN(hiV) && loV > hiV){
          if(dk0 === "jev_lower") hiSel.value = String(loV);
          else loSel.value = String(hiV);
        }
      }
    }
    // 用户 m09981：自定义接口每一页的协议 / 地址 / 模型名，改完写回 jev_apis。
    var pgField = (e.target && e.target.getAttribute) ? e.target.getAttribute("data-jev-pg") : null;
    if(pgField){
      var pg = jevPage();
      if(pgField === "protocol"){
        pg.protocol = String(e.target.value || "systemone");
        JEV_MODELS = [];
        jevSavePages();
        // 协议换了占位符和「实际请求地址」都要跟着变，整张卡重画一次最稳。
        jevRerenderCard();
        return;
      }
      if(pgField === "base"){ pg.base = String(e.target.value || ""); jevPaintEndpoint(); }
      if(pgField === "model"){ pg.model = String(e.target.value || ""); }
      jevSavePages();
      jevRefresh();
      return;
    }
    // v3.53（用户本轮第 4 条）：进阶模式一开一关，下面退避整组的明暗跟着变
    // 用户 m06706：决策模式 / JEV 决策互斥，开一个当场把另一个关掉并存盘。
    // 必须在通用 data-k 分支（末尾那个 scheduleSave）之前拦掉——那里是 700ms 防抖，
    // 半路切走就只存了一半，后端会读到「两个都开」。
    if(dk0 === "advanced_enabled" || dk0 === "jev_enabled"){
      if(e.target.checked) decisionModeMutex(dk0, true);
      if(configCache) configCache[dk0] = !!e.target.checked;
      dirty = true;
      refreshDimRows();
      saveNow();
      return;
    }
    if(dk0 === "smart_trim_enabled"){
      var trimSwitch = e.target;
      if(!trimSwitch.checked){
        if(configCache) configCache[dk0] = false;
        refreshTrimBuffers();
        dirty = true;
        saveNow();
        return;
      }
      // Until confirmed the observable control and any unrelated saves still see OFF.
      trimSwitch.checked = false;
      refreshTrimBuffers();
      mdConfirm("模型智力可能会影响裁切时机，是否开启？", {
        title: "智能裁切", ok: "开启"
      }).then(function(ok){
        if(!ok || !trimSwitch.isConnected) return;
        trimSwitch.checked = true;
        if(configCache) configCache[dk0] = true;
        refreshTrimBuffers();
        dirty = true;
        saveNow();
      });
      return;
    }
    // 用户 2026-11-06：转发图全请求是风险项，打开前先弹一次确认；取消就把开关弹回去。
    if(dk0 === "forward_images_all"){
      var fsw = e.target;
      if(!fsw.checked){
        if(configCache) configCache[dk0] = false;
        dirty = true;
        saveNow();
        return;
      }
      mdDialog({
        title: "转发图片全部请求",
        message: "打开后，合并转发里的图会全部发给模型。\n一条几十张的转发可能让请求涨到十几 MB，也会更贵。\n确定要打开吗？",
        ok: "仍然打开",
        danger: true
      }).then(function(ok){
        fsw.checked = !!ok;
        if(configCache) configCache[dk0] = !!ok;
        dirty = true;
        saveNow();
      });
      return;
    }

    // 用户 m06007：重试取舍这两个开关是双刃剑，拨到开启先弹一次风险确认；
    // 点「点错」就把开关弹回去，不写盘。
    if(dk0 === "retry_take_pending" || dk0 === "timeout_no_retry"){
      var rsw = e.target;
      if(!rsw.checked){
        if(configCache) configCache[dk0] = false;
        dirty = true;
        saveNow();
        return;
      }
      var rf = (schemaCache && schemaCache[dk0]) || {};
      mdDialog({
        title: "是否开启风险选项",
        message: (rf.hint || "") + "\n这是双刃剑功能，开之前想清楚代价。",
        ok: "确定",
        cancel: "点错",
        danger: true
      }).then(function(ok){
        rsw.checked = !!ok;
        if(configCache) configCache[dk0] = !!ok;
        dirty = true;
        saveNow();
      });
      return;
    }
    if(dk0 === "advanced_enabled") refreshDimRows();
    // v3.44：成对行的开关一动，数值框的明暗跟着变
    // 用户 m04896 第 6 条：丢弃文件视频一动，「过滤文件视频」那行的明暗跟着变。
    // 用户 m06021：静默过滤两两并排的开关一动，自己那格条数框的明暗也跟着变。
    if(dk0 && (Object.prototype.hasOwnProperty.call(PAIR_NUM, dk0) ||
               Object.prototype.hasOwnProperty.call(SW_PAIR, dk0) ||
               Object.prototype.hasOwnProperty.call(SILENT_ROWS, dk0) ||
               dk0 === "file_skip_context" ||
               dk0 === "link_card_skip_context")) refreshDimRows();
    // v3.53（用户本轮第 3 条）：配额两个开关互斥，逻辑在 quotaMutex 里（单测能直接调）
    if(dk0 === "quota_hour_enabled" || dk0 === "quota_day_enabled"){
      quotaMutex(dk0, !!e.target.checked);
    }
    // 用户 m10297 第 2 条：唤醒组一行里「触发 / 必回」互斥，逻辑在 wakeMutex。
    if(dk0 && wakeMutex(dk0, !!e.target.checked)){
      dirty = true;
    }
    // v3.16（用户 m40583）：三列标题上的模式开关 + 普通模式列里的两个子开关。
    // 都是互斥的：点开哪个就切到哪个，点已开的那个不算关（总得有一档在用）。
    var msw = (e.target && e.target.closest) ? e.target.closest(".msw") : null;
    if(msw){
      var mkey = msw.getAttribute("data-msw");
      if(mkey === "dev"){
        // v3.53（用户本轮第 4 条）：进阶模式已经是真开关（advanced_enabled，写在行里、带 data-k），
        // dev 列标题上不再生成模式开关，这一段已经没有入口；留着只做兜底——不再把开关弹回去，
        // 也不再拦，免得浏览器里残留的旧 DOM 一点就被打回原形。
        return;
      }
      // v3.33（第 9 条）：曲线开关直接写 bands_enabled；动态调整必须先开曲线；
      // 点普通模式 = 关掉曲线回到计数/概率。
      if(mkey === "bands"){
        var bOn = !!e.target.checked;
        if(!bOn && trgVal() === "adaptive") trgSet(lastNormal);
        if(configCache) configCache.bands_enabled = bOn;
        syncModeUI();
        dirty = true;
        saveNow();   // v3.71（用户 m23596 第 4 条）：曲线开关立刻存，否则马上离开就丢
        return;
      }
      if(mkey === "adaptive"){
        if(ADAPTIVE_PAUSED){ e.target.checked = false; e.target.disabled = true; return; }
        if(!e.target.checked){ e.target.checked = true; return; }
        if(!bandsOn()){
          e.target.checked = false;
          syncModeUI();
          var m1 = document.getElementById("set-msg");
          if(m1){
            m1.textContent = "先开启时段曲线，动态调整要按曲线给的概率来算";
            setTimeout(function(){ if(m1.textContent.indexOf("时段曲线") >= 0) m1.textContent = ""; }, 2600);
          }
          return;
        }
        trgSet("adaptive");
        return;
      }
      if(!e.target.checked){ e.target.checked = true; return; }
      var bEl = document.querySelector("#settings .msw[data-msw='bands'] input");
      if(bEl && bEl.checked){
        bEl.checked = false;
        if(configCache) configCache.bands_enabled = false;
      }
      trgSet(lastNormal);
      return;
    }
    var sub = (e.target && e.target.getAttribute) ? e.target.getAttribute("data-sub") : null;
    if(sub){
      if(!e.target.checked){ e.target.checked = true; return; }
      trgSet(sub === "probability" ? "probability" : "count");
      return;
    }
    if(e.target && e.target.getAttribute && e.target.getAttribute("data-k")){
      dirty = true;
      // 用户 m22098 / m25368：改完立刻按新值刷新配色（全局也按当前值与默认比较）。
      if(configCache && dk0){
        var nvRaw = (e.target.type === "checkbox") ? !!e.target.checked : e.target.value;
        configCache[dk0] = nvRaw;
        if(scopeSid){
          var baseRef = (typeof dmDefaultRef === "function") ? dmDefaultRef(dk0) : null;
          var sameDef = baseRef ? dmSameValue(nvRaw, baseRef.value) : false;
          if(overrideCache){
            if(sameDef) delete overrideCache[dk0];
            else overrideCache[dk0] = nvRaw;
          }
        }
        paintOwnRows();
      }
      // v3.50（用户 m06761 第 4 条）：开关小字改成 <i class='on'>开</i><i class='off'>关</i>
      // 两段，露哪个交给 CSS 的 input:checked —— 这里不能再改 .st 的 textContent，
      // 那样会把两个 <i> 整段替换掉，CSS 就再也没东西可切了。
      scheduleSave();
    }
  });
  // 特殊分支（互斥切档、风险开关等）改完 configCache 会提前返回；事件末尾统一再刷一次配色。
  document.getElementById("settings").addEventListener("change", function(){
    if(typeof paintOwnRows === "function") paintOwnRows();
  });
  // v3.14（用户 m40145）：外号用「+」添加——点开才出现输入框，加完/取消自动收起。
  // ===== 时段曲线（v3.28，用户 m47321）=====
  // 24 小时按 30 分钟切 48 格，每段一个触发概率百分比。配置里存 JSON 文本：
  // [{"s":0,"e":18,"v":8}, ...]，s/e 是槽位（e 不含），后端 _normalize_bands 兜底规整。
  // 目前只存不用：动态模式方案还没定，等他定了再接进判定。
  function saveCoreImg(field, val){
    var msg = document.getElementById("set-msg");
    if(msg) msg.textContent = "保存中…";
    return get("/api/configuration").then(function(d){
      var cfg = (d && d.configuration) || null;
      if(!cfg) throw new Error("读不到框架配置");
      var bot = cfg.bot_config || (cfg.bot_config = {});
      var ic = bot.image_compression || (bot.image_compression = {});
      ic[field] = val;
      return fetch("/api/configuration", {
        method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(cfg)
      }).then(function(r){
        if(!r.ok) throw new Error("HTTP " + r.status);
        coreImgCache = ic;
        coreImgTried = true;
        if(msg) msg.textContent = "图片压缩已保存";
      });
    }).catch(function(e){
      if(msg) msg.textContent = "图片压缩保存失败：" + ((e && e.message) || e);
      // 失败就把界面拉回真实值，别让用户以为存上了。
      return get("/api/configuration").then(function(d){
        var ic2 = d && d.configuration && d.configuration.bot_config &&
                  d.configuration.bot_config.image_compression;
        if(ic2) coreImgCache = ic2;
        coreImgTried = true;
        renderSettings(true);   // 回滚界面：控件可能刚被用户点过，DOM 与缓存不同，必须强制写
      }).catch(function(){});
    });
  }
  async function cachePickScope(sid){
    sid = cacheNormSid(sid);
    cacheScopeSid = sid;
    if(sid === (scopeSid || "")){ renderCacheScopeOptions(); return; }
    // 改了没保存就切走 = 静默丢改动，先问一声（和顶部选择器同一套规矩）
    if(dirty && !(await mdConfirm("有改动还没存完，切走就丢了。继续吗？"))){
      renderCacheScopeOptions();   // 下拉弹回原来那项，别停在没生效的选择上
      return;
    }
    scopeSid = sid;
    settingsScopeChanged();
    cacheScopeSid = sid;
    cacheScopeOv = null;
    cacheScopeErr = "";
    cacheScopeLoading = false;
    dirty = false;
    renderScopeOptions();   // v3.67：顶部卡片跟着换高亮（下拉框已撤）
    var top = document.getElementById("set-msg");
    if(top) top.textContent = "";
    renderCacheScopeOptions();
    loadSettings();   // 一路重载后 loadCacheStats → mountCacheBlock 会按新 sid 拉覆盖
  }
  // 拉这个会话的覆盖：拿不到就按全局值显示，并把「为什么是全局值」写在提示行里，不装成它的值。
  function schedulePricingSave(){
    if(pricingTimer) clearTimeout(pricingTimer);
    pricingPartialSaved = false;
    setPMsg(pricingPendingMessage(false));
    pricingTimer = setTimeout(function(){ pricingTimer = 0; savePricing(); }, PRICING_DELAY);
  }

  function loadPricing(silent){
    var box = document.getElementById("pricing-box");
    if(!box){ pricingCache = pricingCache || []; return; }
    var hours = String(pricingHours);
    var refreshCharts = !!silent || (!pricingCacheAt && !!pricingCacheHours);
    // 同一轮 renderSettings 会调两次 loadPricing；第一次已经回来时 in-flight 守卫抓不到，
    // 这里留 2 秒缓存，第二次直接重画新 DOM，不再多发一份 4.5KB。
    if(!silent && !pricingInFlight && pricingCache && pricingCacheHours === hours && pricingCacheWriteVersion === pricingWriteVersion && Date.now() - pricingCacheAt < 2000){
      paintPricing();
      return Promise.resolve();
    }
    // v4.85：这里原本会把「同 hours 且还在飞」的请求合并成一份，但那样保存成功后的
    // 静默刷新会拿到保存前那份统计（花费 / 请求数停在上一次），同一 tick 里两次
    // loadPricing 也测不出「旧回复不能盖新数据」。现在一律发新请求，靠 pricingLoadSeq
    // 丢弃旧回复；同一次渲染里重复调用由上面那个 2 秒缓存兜住。
    pricingInFlightHours = hours;
    var seq = ++pricingLoadSeq;
    var writeVersion = pricingWriteVersion;
    pricingInFlight = get(API + "/pricing?hours=" + encodeURIComponent(hours)).then(function(d){
      if(seq !== pricingLoadSeq) return;
      if(!d || d.ok === false || !Array.isArray(d.rows)) throw new Error((d && d.detail) || "接口没返回价目");
      var sameRange = !pricingCacheHours || pricingCacheHours === hours;
      var previous = pricingCache || [];
      var rows = d.rows.filter(function(r){ return !pricingRemoved[r.model]; });
      // Statistics can arrive after an acknowledgement: never replace newer prices.
      if(writeVersion !== pricingWriteVersion){
        rows.forEach(function(r){
          var old = previous.filter(function(p){ return p.model === r.model; })[0];
          if(old){ r.in=old.in; r.out=old.out; r.cache=old.cache; r.peak=pricingPeak(old.peak); }
        });
      }
      previous.forEach(function(r){
        var keep = pricingDraft[r.model] || (writeVersion !== pricingWriteVersion && (r.in != null || r.out != null || r.cache != null));
        if(keep && !pricingRemoved[r.model] && !rows.some(function(n){ return n.model === r.model; })){
          // The older range can lack a newly saved row. Keep its identity/prices,
          // but do not carry token counts from a different statistics window.
          rows.push(Object.assign({},r,{input:0,output:0,cached:0,rounds:0,decision_rounds:0,reply_rounds:0,calls:0,plugins:[]}));
        }
      });
      pricingCache = rows;
      pricingCacheAt = Date.now();
      pricingCacheHours = hours;
      pricingCacheWriteVersion = writeVersion;
      pricingUnit = d.unit || "元 / 百万 token";
      // 用户 m13770：高峰时段按哪个时区算的提示已撤，时区不再往下传。
      pricingCost = writeVersion === pricingWriteVersion && d.cost ? d.cost : null;
      pricingHistoryRows = Array.isArray(d.history) ? d.history : [];
      pricingHistoryCost = d.history_cost || null;
      // Only reuse controls when the range and the visible current rows still match.
      var visible = new Set(Array.from(box.querySelectorAll("tr[data-pmodel]"), function(tr){
        return tr.getAttribute("data-pmodel");
      }));
      var active = rows.filter(function(r){ return r.active !== false; });
      var sameRows = active.length === visible.size && active.every(function(r){ return visible.has(r.model); });
      var archive = document.getElementById("p-history");
      if(silent && (archive || visible.size) && sameRows && sameRange){
        var costEl = document.getElementById("p-cost");
        if(costEl) costEl.innerHTML = priceCostHtml();
        archive.innerHTML = pricingHistoryHtml();
        paintCostCells(box);
        paintStatCells(box);
      }else paintPricing();
      // 用户 m19357：图表跟表格是两个接口，表格画完顺手把图也拉一次（20 秒内不重复拉；
      // 保存价目后的静默刷新要强制拉，不然花费还是改价前的）。
      if(refreshCharts){
        // A request started before a price write may still hold both old ledgers.
        pricingTrendPad = pricingTrendPadLoading = null;
        pricingPieInflight = {};
      }
      loadPricingTrend(pricingTrendMode, refreshCharts);
      loadPricingPies(refreshCharts);
    }).catch(function(e){
      if(seq !== pricingLoadSeq) return;
      // Keep the editable table and drafts on a failed range reload.
      if(box.querySelector("#p-current")){
        pricingHours = Number(pricingCacheHours) || pricingHours;
        setPMsg("价目读取失败：" + String((e && e.message) || e), "bad");
      }
      else box.innerHTML = "<div class='phint'>价目读取失败：" + esc(String((e && e.message) || e)) + "</div>";
    }).then(function(){
      if(seq === pricingLoadSeq){ pricingInFlight = null; pricingInFlightHours = ""; }
    });
    return pricingInFlight;
  }

  // 用户 m14599：价目表「请求」列的几行字——0 的不写，别的插件调过的补「插件名 次数」。
  function puLinesHtml(r){
    var out = [];
    var plugs = rowPlugins(r);
    // 用户本轮（图3）：「请求 X / 总请求 X」那一行撤掉——留着跟下面的决策 / 回复 / 插件行重复，
    // 什么模块调的请求就写什么模块；决策 / 回复优先用后端给的真实调用次数（含工具调用步）。
    var hasKind = !!(r && r.has_kind_usage);
    var dec = Number(r && (hasKind ? r.decision_calls : r.decision_rounds)) || 0;
    if(dec > 0) out.push("<span class='pl'>决策 " + esc(fmtNum(dec)) + "</span>");
    var rep = Number(r && (hasKind ? r.reply_calls : r.reply_rounds)) || 0;
    if(rep > 0) out.push("<span class='pl'>回复 " + esc(fmtNum(rep)) + "</span>");
    for(var i = 0; i < plugs.length; i++){
      var p = plugs[i];
      out.push(pluginLineHtml(p, esc(fmtNum(p.calls))));
    }
    // 一行都没有（价目表里存过价、这段时间没调用过）就写个短横，别留个空格子。
    if(!out.length) return "<span class='pl pdim'>—</span>";
    return out.join("");
  }

  function paintPricing(){
    var box = document.getElementById("pricing-box");
    if(!box) return;
    var focus = pricingFocus(box);
    // 用户本轮：费用列按 model 直接查 cost.parts，先建一份映射（parts 是按花费降序的数组）。
    var costParts = Object.create(null);
    if(pricingCost && pricingCost.parts) pricingCost.parts.forEach(function(p){
      if(p && p.model != null) costParts[p.model] = p;
    });
    // 用户 m19842：不做折叠了，只把所选区间里一次都没调用过的模型藏起来（tr.pidle）。
    var list = pricingCache || [];
    var lastVisible = -1, idleCount = 0;
    list.forEach(function(r, i){
      if(r.active === false){ idleCount++; return; }
      lastVisible = i;
    });
    var rows = list.map(function(r, i, arr){
      var d = pricingDraft[r.model] || {};
      var p = pricingPeak(Object.assign(pricingPeak(r.peak), d.peak || {}));
      var inV = d.in !== undefined ? d.in : (r.in == null ? "" : r.in);
      var outV = d.out !== undefined ? d.out : (r.out == null ? "" : r.out);
      var cacheV = d.cache !== undefined ? d.cache : (r.cache == null ? "" : r.cache);
      // 用户 m14209：按次计价拆成「开关（高峰价左边，默认关）+ 单价框」。
      // 单价框留在输出单价后面；开关关着时框禁用、也填不进去，空着 = 按 token 算。
      var perCallV = d.per_call !== undefined ? d.per_call : (r.per_call ? r.per_call : "");
      // 开关读法：草稿里动过就以草稿为准（勾了还没填数字时，重绘不能立刻弹回未勾），
      // 否则看这条已有按次单价（旧数据也只存了价，按 > 0 反推）。
      var perOn = d.per_call_on !== undefined ? !!d.per_call_on
        : (String(perCallV).trim() !== "" && Number(perCallV) > 0);
      // 用户 m20332：渠道可以手填（r.provider 是价目表里存的覆盖值），没填时把
      // 自动识别的结果当占位提示，一眼能看出框架认成了什么。
      // 占位符用后端单独给的 provider_auto（不受手填影响），不然保存后占位会变成刚填的值。
      var autoSrc = r.provider_auto || r.provider_id || "来源未记录";
      // v4.9x（用户本轮图2 后半句）：最后一行下面补一根灰线，把价目表收个口（只加最后一行）
      // 用户 m19357：收起时把最近 24 小时没用过的行标成 pidle（CSS 隐藏），
      // 最后一行那根收口灰线跟着「最后一行看得见的」走。
      var trCls = [];
      if(i === lastVisible) trCls.push("plast");
      if(r.active === false) trCls.push("pidle");
      var lastCls = trCls.length ? " class='" + trCls.join(" ") + "'" : "";
      return "<tr" + lastCls + " data-pmodel='" + esc(r.model) + "'>" +
        "<td class='pm'><span class='pmc'>" +
          "<button type='button' class='pdel' data-pdel='" + esc(r.model) + "' title='删除这个模型的价格，要点两次确认'>删除</button>" +
          "<span class='pname'>" + esc(r.model_name || r.model) + "</span></span>" +
          "<span class='psrcline'><span class='psrc-lb'>渠道</span>" +
            "<input class='psrc-inp' type='text' maxlength='60' data-pfield='provider' placeholder='" +
            esc(autoSrc) + "' value='" +
            esc(d.provider !== undefined ? d.provider : (r.provider || "")) + "'></span></td>" +
        pricePairHtml("in", inV, p.in) + pricePairHtml("cache", cacheV, p.cache) + pricePairHtml("out", outV, p.out) +
        "<td class='pper'><input data-pfield='per_call' type='number' min='0' step='0.001' placeholder='关' aria-label='按次单价' value='" + esc(perCallV) + "'" + (perOn ? "" : " disabled") + "></td>" +
        // 用户 m00443：请求 / 决策 / 回复各一行，token 拆成入 / 缓存 / 出三行，再加一列缓存命中率。
        // 用户 m14599：0 的不写（以前每行都挂「决策 0 / 回复 0」，一列全是 0 看不出重点）；
        // 别的插件调过这个模型的，按「插件名 次数」再补几行，名字跟着设置页的改名走。
        "<td class='pu'><span class='puc'>" + puLinesHtml(r) + "</span></td>" +
        "<td class='pt'>" + tokenCellHtml(r) + "</td>" +
        "<td class='ph'>" + hitRateCellHtml(r) + "</td>" +
        // 用户本轮：紧跟缓存命中率的「费用」列——这一行在当前区间的花费。
        "<td class='pcostc'>" +
          costCellHtml(r, costParts[r.model] || null) + "</td>" +
        "<td class='psw'><input type='checkbox' data-pfield='per_call_on' aria-label='按次计价'" + (perOn ? " checked" : "") + "></td>" +
        "<td class='psw'><input type='checkbox' data-pfield='peak.enabled'" + (p.enabled ? " checked" : "") + "></td>" +
        "<td class='psw'><input type='checkbox' data-pfield='peak.weekends'" + (!p.weekends ? " checked" : "") + "></td>" +
        "<td class='pschedule'>" + pricingPeriodsHtml(p) + "</td></tr>";
    }).join("");
    if(!rows) rows = "<tr><td colspan='13' class='pempty'>还没有用过的模型。插件跑过一轮之后这里会自动出现——模型名是自动识别的，不用手动添加。</td></tr>";
    else if(lastVisible < 0) rows = "<tr><td colspan='13' class='pempty'>这段时间没有调用过任何模型，都藏起来了。</td></tr>";
    pricingIdleCount = idleCount;
    box.innerHTML =
      "<div class='ptop'>" +
        "<span class='prange' id='p-range'>" + priceRangeHtml() + "</span>" +
        "<span class='pcost' id='p-cost'>" + priceCostHtml() + "</span>" +
        "</div>" +
      "<div id='p-current'>" +
      "<table class='ptable'><thead><tr><th>模型 / 来源</th><th>输入单价</th><th>缓存命中单价</th><th>输出单价</th><th>按次单价</th>" +
        "<th>请求</th><th>token</th><th>缓存命中率</th>" +
        "<th>费用</th>" +
        "<th>按次计价</th><th>高峰价</th><th>周末谷价</th>" +
        // 用户 m13770：表头不再挂「按哪个时区算」的悬浮提示。
        "<th>高峰时段</th></tr></thead><tbody>" + rows + "</tbody></table></div>" +
      "<div id='p-history'>" + pricingHistoryHtml() + "</div>" +
      // 用户 m23331：底部那两行小字都撤了——「另有 N 个模型没调用」挪到顶部总花费右边，
      // 高峰时段按哪个时区算收进表头「高峰时段」的悬浮提示里。
      // 用户 m19357：表格下面一行两张图（柱 + 折线 / 饼图），内容由 paintPricingTrend 填。
      "<div class='pcharts' id='p-charts'></div>" +
      "<div class='padd'><span class='phint' id='p-msg'></span>" +
        "<span class='pstat' id='p-stat'></span></div>";
    bindPricing();
    paintPricingTrend();
    restorePricingFocus(box, focus);
    if(Object.keys(pricingDraft).length) setPMsg(pricingPendingMessage(pricingPartialSaved));
  }

  // 用户 m10749 第 3 条：删除按钮的「确认」态——第一次点只变成「确认」，3 秒不点第二次自动复位。
  function bindPricing(){
    var box = document.getElementById("pricing-box");
    if(!box) return;
    // 用户 m10749 第 3 条：区间胶囊——点了就换 hours 重新拉一次价目
    var range = document.getElementById("p-range");
    if(range) range.onclick = function(ev){
      var b = (ev.target && ev.target.closest) ? ev.target.closest("[data-phours]") : null;
      if(!b) return;
      var h = Number(b.getAttribute("data-phours")) || 24;
      if(h === Number(pricingHours)) pricingCacheAt = 0;
      pricingHours = h;
      loadPricing();
    };
    // v3.44（用户 m04471 第 2 条）：价目行的删除按钮
    // 用户 m10749 第 3 条：第一次点只变「确认」，第二次点才真删。
    box.onclick = function(ev){
      var btn = (ev.target && ev.target.closest) ? ev.target.closest("[data-pdel]") : null;
      if(!btn) return;
      var name = btn.getAttribute("data-pdel") || "";
      if(!name) return;
      if(btn.getAttribute("data-armed") !== "1"){ armPricingDelete(btn); return; }
      if(pdelTimer){ clearTimeout(pdelTimer); pdelTimer = 0; }
      var previousRow = (pricingCache || []).find(function(r){ return r.model === name; });
      var previousDraft = pricingDraft[name];
      pricingRemoved[name] = true;
      pricingWriteVersion++;
      pricingCache = (pricingCache || []).filter(function(r){ return r.model !== name; });
      try{ delete pricingDraft[name]; }catch(e){}
      paintPricing();
      setPMsg("已删除 " + name);
      // Suppress only requests that could have read pre-delete state; the server owns future visibility.
      function finishDelete(error){
        delete pricingRemoved[name];
        pricingCacheAt = 0;
        if(error){
          if(previousRow) pricingCache.push(previousRow);
          if(previousDraft) pricingDraft[name] = previousDraft;
          paintPricing();
          setPMsg(error, "bad");
        }
        // A pending range GET can contain the old rate. Replace it with a fresh request.
        if(!error) loadPricing(true);
        else if(pricingInFlight) loadPricing();
      }
      post(API + "/pricing/delete?values=" + encodeURIComponent(JSON.stringify({model:name,hours:pricingHours})))
        .then(function(d){
          finishDelete(d && d.ok ? "" : (d && d.detail) || "删除失败");
        }, function(e){ finishDelete("删除失败：" + String((e && e.message) || e)); });
    };
    function changed(ev){
      var target=ev.target;
      var tr=target && target.closest ? target.closest("tr[data-pmodel]") : null;
      var field=target && target.getAttribute ? target.getAttribute("data-pfield") : "";
      if(!tr || !field) return;
      var name=tr.getAttribute("data-pmodel");
      var d=pricingDraft[name] || (pricingDraft[name]={});
      var value=target.type === "checkbox" ? !!target.checked : target.value;
      // 用户 m00153：分钟只有 00 / 30；时间框选完（change）才夹一次，选的过程中不动它的值。
      if(target.type === "time" && ev.type === "change"){
        var snapped=snapClock(target.value);
        if(snapped !== target.value) target.value=snapped;
      }
      if(field.indexOf("peak.") === 0){
        var key=field.slice(5);
        if(["in","out","cache","enabled","start","end","weekends"].indexOf(key) < 0) return;
        var peak=d.peak || (d.peak={});
        if(key === "start" || key === "end"){
          peak.periods=pricingPeriodsFromRow(tr);
          peak.start=peak.periods.length ? peak.periods[0].start : "";
          peak.end=peak.periods.length ? peak.periods[0].end : "";
        }else peak[key]=key === "weekends" ? !value : value;
      }else if(field === "per_call_on"){
        // 用户 m14209：开关管左侧单价框的可用性。关掉时把单价清空，保存回去就是 0（按 token 算），
        // 不会出现「开关关着、价还留在文件里」这种看不懂的状态。
        d.per_call_on = value;
        var callInp = tr.querySelector("[data-pfield='per_call']");
        if(value){
          d.per_call = callInp ? String(callInp.value || "").trim() : "";
          if(callInp){ callInp.disabled = false; callInp.focus(); }
        }else{
          d.per_call = "";
          if(callInp){ callInp.value = ""; callInp.disabled = true; }
        }
      }else if(["in","out","cache","provider","per_call"].indexOf(field) >= 0) d[field]=value;
      else return;
      // 用户 m00153：时间框在原生选择器里每点一下都会发 input，只记草稿；等 change（选完）再保存。
      if(target.type === "time" && ev.type === "input") return;
      schedulePricingSave();
    }
    box.oninput=changed;
    box.onchange=changed;
    // 用户 m19975：图表按日历切——七天 / 本月 / 上月，默认本月。
    // 绑在 #p-charts 上而不是按钮本身：paintPricingTrend 会重画里面的按钮，绑按钮上会丢。
    // 用户 m07372：饼卡的弹层画在饼卡自己身上，paintPricingTrend 只重画柱图那张卡，
    // 所以饼按钮点了 open 变了页面不动。日历和弹层可能归柱图也可能归某张饼，两边都重画。
    function paintPricingCalOwner(){
      paintPricingTrend();
      paintPricingPies();
    }
    var tcharts = document.getElementById("p-charts");
    if(tcharts) tcharts.onclick = function(ev){
      var t = ev.target;
      if(!t || !t.closest) return;
      var b = t.closest("[data-prange]");
      if(b){
        var k = b.getAttribute("data-prange") || "default";
        pricingCal.open = false;
        if(k === pricingTrendMode && pricingTrend){ paintPricingTrend(); return; }
        pricingWinEnd = "";
        loadPricingTrend(k, true);
        return;
      }
      // 用户 m29947：右上角只剩一个按钮，点开是快捷区间 + 左右两个日历。
      var trBtn = t.closest("[data-trange]");
      if(trBtn){
        var wasOpen = pricingCal.open;
        pricingCal.open = !wasOpen;
        if(!wasOpen) seedPricingCal("trend", pricingCustom.start, pricingCustom.end);
        paintPricingCalOwner();
        return;
      }
      var calNav = t.closest("[data-cal-nav]");
      if(calNav){
        var ym0 = pricingCal.ym || pdFmt(pdToday()).slice(0, 7);
        var nd = new Date(Number(ym0.slice(0, 4)), Number(ym0.slice(5, 7)) - 1 + Number(calNav.getAttribute("data-cal-nav")), 1);
        pricingCal.ym = nd.getFullYear() + "-" + ("0" + (nd.getMonth() + 1)).slice(-2);
        paintPricingCalOwner();
        return;
      }
      var calD = t.closest("[data-cal-d]");
      if(calD){
        var dv = calD.getAttribute("data-cal-d");
        if(!pricingCal.start || pricingCal.end || dv < pricingCal.start){
          pricingCal.start = dv; pricingCal.end = "";
        }else{
          pricingCal.end = dv;
        }
        paintPricingCalOwner();
        return;
      }
      var calOk = t.closest("[data-cal-apply]");
      if(calOk){
        if(!pricingCal.start) return;
        var tgt = pricingCal.target || "trend";
        var s0 = pricingCal.start, e0 = pricingCal.end || pricingCal.start;
        if(tgt === "trend"){
          pricingCustom.start = s0;
          pricingCustom.end = e0;
          pricingCal.open = false;
          pricingWinEnd = "";
          loadPricingTrend("custom", true);
        }else{
          var pie4 = pricingPieById(tgt);
          if(!pie4) return;
          pie4.start = s0; pie4.end = e0; pie4.open = false;
          loadPricingPie(pie4.id, true);
        }
        return;
      }
      // 用户 m20864 图5：点饼心改成弹出居中详情窗口，不再把这张卡撑满一行挤开其它卡。
      var hit = t.closest(".ppie-hit");
      if(hit){
        var zcard = hit.closest(".pchart-pie");
        var zpie = zcard ? pricingPieById(zcard.getAttribute("data-pie")) : null;
        if(!zpie) return;
        openPricingPieModal(zpie.id);
        return;
      }
      var qb = t.closest("[data-q]");
      if(qb){
        var pie = pricingPieById(qb.getAttribute("data-pie"));
        if(!pie) return;
        var q = pricingQuickRange(qb.getAttribute("data-q"));
        pie.start = q.start; pie.end = q.end; pie.open = false;
        pricingCal.open = false;
        loadPricingPie(pie.id, true);
        return;
      }
      var tb = t.closest(".pdp-btn");
      if(tb){
        var pie3 = pricingPieById(tb.getAttribute("data-pie"));
        if(!pie3) return;
        var was = pie3.open;
        pricingPies.forEach(function(p){ p.open = false; });
        pricingCal.open = false;
        pie3.open = !was;
        if(pie3.open) seedPricingCal(pie3.id, pie3.start, pie3.end);
        paintPricingPiePopups();
        return;
      }
      // 点别处收起日历（点日历里面不算）
      if(!t.closest(".pdp") && (pricingPies.some(function(p){ return p.open; }) || pricingCal.open)){
        var hadCal = pricingCal.open;
        pricingPies.forEach(function(p){ p.open = false; });
        pricingCal.open = false;
        if(hadCal) paintPricingCalOwner(); else paintPricingPiePopups();
      }
    };
    // 用户 m23442：柱图上滚轮按天翻窗口（七天 / 十四天两档才翻）。
    // 用户 m29947：方向反过来（往下滚 = 往后一天）；只有指针落在左右两根轴之间才翻图，
    // 轴外面滚的是整页，不拦。
    // 用户 m09125：滚轮一下子拉满时，以前每个 wheel 事件立刻翻一天、立刻请求，
    // 视觉上直接闪到最左/最右。改成排队：滚几格排几格。
    // 用户 m17464：一次滚两格要一口气走完，中间不能停一下再走——连滚的格数先进队列，走完一格接着走下一格。
    // 用户 m18000：一批走完要等这一批的滑动动画真正结束再放下一批，不然下一批会在半路打断上一批。
    var PRICING_PAN_STEP_MS = 0, PRICING_WHEEL_UNIT = 100;
    // 用户 m20864 图5：一次滚轮只走一天；连滚几格排进队列，每格一段等速动画首尾相接。
    // 用户 m26146 图4：连滚时一次消费整队（最多 5 天），不要在每格之间停一下。
    // 用户 m32065：攒批窗口保留（用户 m18000 要的是「滚几格攒一批走完」），但不能每来一格就 reset 定时器——
    // 那样手不停时定时器永远不触发，实测连滚 12 格、340ms 里画面一动不动，停手才整队跳一下，看着又卡又突兀。
    // 现在同一批只排一次，窗口内新来的格数只加到队列上，由 pricingPanStep 一次消费。
    var PRICING_PAN_BATCH_MS = 45;
    var PRICING_PAN_MAX_STEPS = 5, PRICING_PAN_QUEUE_MAX = 20;
    var pricingPanBatchTimer = 0;
    // 用户 m26146 图4：下一批提前 80ms 接上，别等这一格完全停住再走下一格。
    var PRICING_PAN_OVERLAP_MS = 80;
    // 用户 m09563：窗口已经到头（默认窗口的右端就是今天）时，滚轮再往下翻不动；
    // 以前照样 preventDefault，页面不滚、图也不翻，手感像卡住再闪一下。到头就放行，让整页照常滚。
    function pricingPanClamp(end, dir){
      // 用户 m15463：一屏画几天由实际数据决定（lib-3.js 的 pricingWinSpan），
      // 按取数窗口算会以为能放 28 天，往回翻一格就到底了。
      var today = pdToday(), days = pricingWinSpan();
      var minEnd = pdAdd(new Date(today.getFullYear(), today.getMonth(), 1), days - 1);
      if(minEnd > today) minEnd = today;
      var next = pdAdd(end, dir);
      if(next > today) next = today;
      if(next < minEnd) next = minEnd;
      return next;
    }
    // 队列里还没走完的格子也算上：排到一半就到头了，剩下的滚轮该交给整页。
    function pricingPanAvail(dir){
      var r = pricingWinRange();
      var end = pdParse(r.end) || pdToday();
      var queued = pricingPanClamp(end, pricingPanQueue || 0);
      var today = pdToday(), days = pricingWinSpan();
      var minEnd = pdAdd(new Date(today.getFullYear(), today.getMonth(), 1), days - 1);
      if(minEnd > today) minEnd = today;
      var left = dir > 0 ? pdDays(today, queued) : pdDays(queued, minEnd);
      return left > 0 ? left : 0;
    }
    function pricingPanStep(){
      if(pricingPanBusy || !pricingPanQueue) return;
      if(!pricingWinScrollable()){ pricingPanQueue = 0; return; }
      var dir = pricingPanQueue > 0 ? 1 : -1;
      var r = pricingWinRange();
      var end = pdParse(r.end);
      // 用户 m17464：队列里攒了几格就一次走几格（上限 PRICING_PAN_MAX_STEPS，
      // 连滚十几格也不会整张图横扫过去），中间不再一格一格停。
      var want = Math.min(Math.abs(pricingPanQueue), PRICING_PAN_MAX_STEPS);
      var next = end, moved = 0;
      while(moved < want){
        var cand = pricingPanClamp(next, dir);
        if(pdDays(cand, next) === 0) break;
        next = cand;
        moved += 1;
      }
      if(!moved){ pricingPanQueue = 0; return; }
      pricingPanQueue -= dir * moved;
      // 用户 m30335：连着滚几格就记几格，平移距离按格数算。
      pricingPanDays += dir * moved;
      pricingAnimDir = dir;
      pricingWinEnd = pdFmt(next);
      // 用户 m05422：以前是 45ms 防抖——连着滚的时候一次都不重画，停手才跳一格，
      // 看着像卡住再闪过去。改成每格立刻重画：上一帧滑到哪儿由 pricingPanFrom 接着算，
      // 请求带序号，晚回来的旧响应会被丢掉。
      clearTimeout(pricingWinTimer);
      pricingWinTimer = 0;
      pricingPanBusy = true;
      loadPricingTrend(pricingTrendMode, false).then(function(){
        // 用户 m18000：等这一批的滑动动画走完再放开（pricingPanDurMs 是这一帧算出来的时长）。
        // 用户 m26146 图4：不再额外 +8ms，下一批在上一段动画结束前 80ms 接上。
        var wait = Math.max(0, (pricingPanDurMs || 0) - PRICING_PAN_OVERLAP_MS);
        setTimeout(function(){ pricingPanBusy = false; pricingPanStep(); }, wait);
      });
    }
    if(tcharts) tcharts.onwheel = function(ev){
      if(ev.target && ev.target.closest && ev.target.closest(".pchart-pie")) return;
      var svg = ev.target && ev.target.closest ? ev.target.closest(".pchart-svg") : null;
      if(!svg || !pricingGeom) return;
      var rc = svg.getBoundingClientRect();
      if(!rc.width) return;
      var sc = rc.width / pricingGeom.W;
      // 用户 m09686：可触发滚动的范围收窄到图表绘图区——顶部标题行不算，左右各让出半个柱位，
      // 免得鼠标只是从卡片边缘划过就把整页的滚动吃掉。
      var half = pricingGeom.slot * 1 * sc;
      var x0 = rc.left + pricingGeom.padL * sc + half, x1 = rc.left + (pricingGeom.W - pricingGeom.padR) * sc - half;
      var y0 = rc.top + (pricingGeom.padT + 12) * sc, y1 = rc.bottom;
      if(ev.clientX < x0 || ev.clientX > x1 || ev.clientY < y0 || ev.clientY > y1) return;
      var dy = Number(ev.deltaY) || 0;
      if(!dy) return;
      // 用户 m20864 图5：指针落在图里就吃掉滚轮——翻到头也不放行整页。
      // 以前到头或固定区间就把事件让给页面，快滚时整页会突然跟着动。
      ev.preventDefault();
      if(!pricingWinScrollable()){
        // 固定区间（本周 / 上周 / 本月…）不翻窗口，滚轮在图上等于无效，但也不许带动整页。
        pricingWheelAcc = 0;
        return;
      }
      // 一格 = 100px：鼠标滚轮一格约 100；触控板是小步长，攒够一格才算一天。
      var unit = ev.deltaMode === 1 ? 16 : (ev.deltaMode === 2 ? 400 : 1);
      var px = dy * unit;
      var dir = px > 0 ? 1 : -1;
      var avail = pricingPanAvail(dir);
      if(!avail){ pricingWheelAcc = 0; return; }
      if(pricingWheelAcc && (pricingWheelAcc > 0 ? 1 : -1) !== dir) pricingWheelAcc = 0;
      pricingWheelAcc += px;
      var n = Math.floor(Math.abs(pricingWheelAcc) / PRICING_WHEEL_UNIT);
      if(!n) return;
      // 只剩这么多天：多出来的格子不排队，免得排到一半到头、页面又不动。
      if(n > avail){ n = avail; pricingWheelAcc = 0; }
      else pricingWheelAcc -= dir * n * PRICING_WHEEL_UNIT;
      // 用户 m20864 图5：一次只走一天，连滚几格就排几格——每格一段等速动画首尾相接，不再一格停一下。
      pricingPanQueue += dir * n;
      if(pricingPanQueue > PRICING_PAN_QUEUE_MAX) pricingPanQueue = PRICING_PAN_QUEUE_MAX;
      if(pricingPanQueue < -PRICING_PAN_QUEUE_MAX) pricingPanQueue = -PRICING_PAN_QUEUE_MAX;
      // 用户 m32065：这批只排一次定时器。滚轮继续来只把格数加进队列，不再把定时器往后推——
      // 一直 reset 会让手不停时画面完全不动，停手才整队跳。
      // 上一段动画还在走（pricingPanBusy）时不用排：pricingPanStep 走完会用队列里剩下的格数接着走。
      if(pricingPanBusy) return;
      if(!pricingPanBatchTimer){
        pricingPanBatchTimer = setTimeout(function(){
          pricingPanBatchTimer = 0;
          pricingPanStep();
        }, PRICING_PAN_BATCH_MS);
      }
    };
  }


  function savePricing(){
    if(pricingTimer){ clearTimeout(pricingTimer); pricingTimer=0; }
    if(pricingSaving){ pricingSaveQueued=true; return; }
    var models=collectPricing();
    // Saving a neighbor must not convert a returned model's default zeros into an explicit free rate.
    (pricingCache || []).forEach(function(r){
      if(r.price_cleared && !pricingDraft[r.model]) delete models[r.model];
    });
    var error=validatePricing(models);
    if(error){ setPMsg(error,"bad"); return; }
    var names=Object.keys(models), deferredPeak=Object.create(null), blankOrdinary=Object.create(null);
    Array.prototype.forEach.call(document.querySelectorAll("#pricing-box tr[data-pmodel]"), function(tr){
      blankOrdinary[tr.getAttribute("data-pmodel")]=["in","out","cache"].every(function(k){
        var el=tr.querySelector("[data-pfield='" + k + "']");
        return !String(el && el.value || "").trim();
      });
    });
    names.forEach(function(m){
      if(!pricingPeakIncomplete(models[m].peak)) return;
      deferredPeak[m]=true;
      var old=(pricingCache || []).filter(function(r){ return r.model === m; })[0];
      // Stage incomplete intervals locally, never disable them or overwrite a legal saved peak.
      if(old && old.peak && !pricingPeakIncomplete(pricingPeak(old.peak))) models[m].peak=pricingPeak(old.peak);
      else{
        delete models[m].peak;
        // A peak-only draft must not turn an entirely unpriced row into three explicit free prices.
        if(blankOrdinary[m] && !models[m].provider && (!old || (old.in == null && old.out == null && old.cache == null))) delete models[m];
      }
    });
    names=Object.keys(models);
    var sentDraft=JSON.parse(JSON.stringify(pricingDraft));
    pricingSaving=true;
    setPMsg("保存中…");
    post(API + "/pricing?values=" + encodeURIComponent(JSON.stringify({models:models}))).then(function(d){
      if(!d || !d.ok){ setPMsg((d && d.detail) || "保存失败","bad"); return; }
      var saved=d.models || {};
      pricingWriteVersion++;
      (pricingCache || []).forEach(function(r){
        var s=saved[r.model];
        if(s) r.price_cleared = false;
        r.in=s ? s.in : null; r.out=s ? s.out : null; r.cache=s ? s.cache : null;
        r.peak=s && s.peak ? pricingPeak(s.peak) : null;
        r.provider=s ? String(s.provider || "") : "";
      });
      Object.keys(sentDraft).forEach(function(m){
        var current=pricingDraft[m], sent=sentDraft[m];
        if(!current || !models[m]) return;
        ["in","out","cache","provider"].forEach(function(k){ if(current[k] === sent[k]) delete current[k]; });
        if(!deferredPeak[m] && JSON.stringify(current.peak) === JSON.stringify(sent.peak)) delete current.peak;
        if(!Object.keys(current).length) delete pricingDraft[m];
      });
      // 用户 m00153：保存后只静默换掉花费与统计，不重画整张表——重绘会把正在点选的时间框打断。
      pricingPartialSaved=true;
      if(Object.keys(pricingDraft).length) setPMsg(pricingPendingMessage(true));
      else setPMsg(names.length ? "已保存 " + names.length + " 个模型的价目" : "已保存（表里还没有价格）","ok");
      loadPricing(true);
    }).catch(function(e){
      setPMsg("保存失败：" + String((e && e.message) || e),"bad");
    }).then(function(){
      pricingSaving=false;
      if(pricingSaveQueued){ pricingSaveQueued=false; savePricing(); }
    });
  }

  // v3.71（用户第 7 条）：「高级模式 · 动态调整」不再单独占一列，这几项平铺在曲线说明下面一行。
  // 只在曲线开着时可用（动态调整必须建立在曲线上）；私聊作用范围下整组不画。
  // v3.72（用户第 6 / 8 / 9 条）：删掉「最少天数」；「统计回看」跟着 schema 改叫「数据使用」；
  // 「按星期分桶」与「分桶回看」并成一行「使用星期数据 [8] 周 [开关]」（键改 adaptive_weekday_window_weeks）。
  function renderAdaptiveRow(){
    var box = document.getElementById("bd-adaptive");
    if(!box) return;
    box.innerHTML = adaptiveItemsHtml();
    var sw = box.querySelector("input[data-adtrg]");
    if(sw){
      sw.onchange = function(){
        if(ADAPTIVE_PAUSED){ paintAdaptiveRow(); return; }
        trgSet(this.checked ? "adaptive" : (lastNormal || "count"));
        // 段上的数字跟着换口径：动态模式显示「目前概率」，普通模式显示配置值
        refreshBandBox();
      };
    }
    // v3.72（用户第 7 / 9 条）：这两个框填小了没意义——数据使用最少 7 天、回看 4-52 周。
    // change / 失焦时夹回范围内，框里也改成夹过的数；change 在 #settings 那个委派保存之前跑，
    // 所以存下去的也就是夹过的值。
    Array.prototype.forEach.call(box.querySelectorAll("input[type=number][data-k]"), function(inp){
      var k = inp.getAttribute("data-k");
      var lim = ADAPTIVE_LIM[k];
      if(!lim) return;
      function fix(){
        var n = parseInt(String(inp.value || "").replace(/[^0-9]/g, ""), 10);
        if(!isFinite(n)) n = lim[0];
        if(n < lim[0]) n = lim[0];
        if(n > lim[1]) n = lim[1];
        if(String(n) !== String(inp.value)) inp.value = n;
      }
      inp.addEventListener("change", fix);
      inp.addEventListener("blur", fix);
    });
    // v3.72（用户第 9 条）：「使用星期数据」关着时，周数框压暗；点开关立刻跟着变
    var wkSw = box.querySelector("input[data-k='adaptive_weekday_bucket']");
    var wkBox = box.querySelector("[data-adwk]");
    if(wkSw && wkBox){
      wkSw.onchange = function(){
        wkBox.classList.toggle("dimv", !this.checked);
        // v3.83（用户 m03849 图4）：这个开关原来只改压暗，configCache 要等保存回来才更新——
        // 刚拨完立刻点段上的概率，面板还是旧形态（该有按星期那七行的时候没有），要等一会儿才好。
        // 现在当场把值写进 configCache、把旧统计丢掉重取，面板一定按新状态画。
        if(configCache) configCache["adaptive_weekday_bucket"] = !!this.checked;
        bandStatsData = null;
        bandStatsAfterSave = scopeSid;
        closeBandPop();
        loadBandStats();
      };
    }
    paintAdaptiveRow();
  }
  // v3.71（用户第 6 条）：时段统计（GET /band-stats）——段上的「目前概率」与动态模式面板都读它。
  // 接口没就绪 / 报错就退回只显示配置值，面板统计写「暂无数据」。
  function bandCommit(){
    if(!bandBands) return;
    var txt = JSON.stringify(bandBands);
    var el = document.getElementById("bands-val");
    if(el) el.value = txt;
    if(configCache) configCache.time_bands = txt;
    if(trgVal() === "adaptive") bandStatsAfterSave = scopeSid;
    dirty = true;
    scheduleSave();
  }
  // 图内按钮和极窄段编辑器共用写回路径：休息只改变标记，不覆盖手动概率和目标。
  function toggleBandRest(mi){
    if(!bandBands || !bandBands[mi]) return;
    if(bandBands[mi].rest) delete bandBands[mi].rest;
    else bandBands[mi].rest = true;
    bandCommit();
    paintBandChart();
  }
  function deleteBand(di){
    if(!bandBands || bandBands.length <= 1 || !bandBands[di]) return;
    // 并进前一段；第一段并进后一段。
    if(di > 0) bandBands[di - 1].e = bandBands[di].e;
    else bandBands[1].s = bandBands[0].s;
    bandBands.splice(di, 1);
    bandSel = Math.max(0, di - 1);
    bandCommit();
    paintBandChart();
  }
  function openBandPop(idx, host){
    if(!bandBands || !bandBands[idx]) return;
    closeBandPop();
    var b = bandBands[idx];
    // v3.81（用户 m02645 图3）：两件事——① 休息时段不走「动态调整」那张面板，它只有一件事：
    // 改休息概率（默认 2%，显示的也得是 2%，不是段上的 10%）；② 开了「使用星期数据」后，
    // 目标值要按 7 天分别设（面板变宽一行一天）。
    // v3.83（用户 m03849 图4）：以页面上那个开关的当前状态为准。configCache 要等保存
    // 回来才更新，刚拨完开关就点段会拿到旧值，面板形态就慢半拍。
    var wkSwNow = document.querySelector("#bd-adaptive input[data-k='adaptive_weekday_bucket']");
    var wkOn = wkSwNow ? !!wkSwNow.checked : !!(configCache && configCache["adaptive_weekday_bucket"]);
    var dyn = (trgVal() === "adaptive") && bandsActive() && !b.rest;
    var stat = bandStatOf(b);
    var pop = document.createElement("div");
    pop.className = "bd-pop" + (dyn ? (wkOn ? " wide wk" : " wide") : " one");
    pop.id = "bd-pop";
    // 用户 m03323：wk 面板里还带着每一天的数据，统计没到时先用「—」占位，
    // 等 loadBandStats 回来由 refreshWeekCells 只回填数据格（不重画面板）。
    if(dyn && wkOn){
      pop.setAttribute("data-wk", "1");
      pop.setAttribute("data-wk-idx", String(idx));
    }
    // v3.73（用户 m24640 第 5/7 条）：这一段标了月亮就是休息时段，面板里多一行「休息概率」
    var restRow = b.rest
      ? ("<div class='bp-row'><span>休息时段回复概率</span>" +
         "<span class='bp-ri'><input type='text' inputmode='numeric' autocomplete='off' maxlength='3'" +
         " id='bp-rp' value='" + bandRestProb() + "'><b>%</b></span></div>")
      : "";
    var h = "";
    if(!dyn){
      if(b.rest){
        // v3.81（用户 m02645 图3 第三点）：休息时段只有「休息概率」一件事——段上的概率
        // 对它不起作用，所以这里根本不显示 bp-v，显示的 2% 就是 bandRestProb 的值。
        h = "<button type='button' class='bp-x' data-bp='cancel' title='关闭'>×</button>" +
            "<div class='bp-t'>" + slotTime(b.s) + "–" + slotTime(b.e) +
            " <i class='bp-moon' title='这段时间被标成休息时段'>☾ 休息时段</i></div>" +
            // 用户 m03291：标签改「休息时段回复概率」，下面那排描述不要了（改完自动保存是隐藏行为，不写也照样存）
            restRow;
      } else {
        // v3.72（用户第 1 条）：只有一件事——改这一段的概率。一个居中的数字框（type=text +
        // inputmode=numeric，没有上下箭头）、只收 0-100 的整数；没有「保存 / 取消」，
        // 改完 300ms 自动落库；右上角一个 × 收起。
        h = "<button type='button' class='bp-x' data-bp='cancel' title='关闭'>×</button>" +
            "<div class='bp-t'>" + slotTime(b.s) + "–" + slotTime(b.e) + "</div>" +
            "<div class='bp-one'><input type='text' inputmode='numeric' autocomplete='off' " +
            "maxlength='3' id='bp-v' value='" + b.v + "'><b>%</b></div>" +
            "<div class='bp-note'>改完自动保存</div>";
      }
    } else {
      var goal;
      if(wkOn){
        // v3.81（用户 m02645 图3 第一点）：开了「使用星期数据」就一天一行——每个星期的数据
        // 都不一样，统一设一个目标等于白设。空白 = 这天不设（后端回落到统一的 tr / tp）。
        // 用户 m03323：既然一天一行，上面那四行「每天平均」也不能再统一写一份——
        // 每行左边写这一天在这个时段的平均（消息 · 触发 · 回复 · 回复率），右边才是这一天的目标。
        var todayIdx = (new Date().getDay() + 6) % 7;
        var trs = b.trw || [], tps = b.tpw || [];
        var wkr = bandWeekRows(b);
        // v3.83（用户 m03849 图5）：右边两列光有列名（还藏在 title 里）小白看不懂，
        // 面板里直接写一行说明：填哪个、另一个怎么来的、留空算什么。
        goal = "<div class='bp-goal bp-goal-wk'>" +
               // v3.84（用户 m04192）：原来这段是一整句自动折行，会从「留空」中间断开。
               // 现在按「怎么填 / 留空算什么」拆成两行，各自都短到不会二次折行。
               "<span class='bp-wnote'>" +
                 "<span class='bp-wn1'>右边两列填一边就行：<b>次数/天</b>＝这天想回几次，" +
                 "<b>概率/条</b>＝每条消息回的概率。</span>" +
                 "<span class='bp-wn1'>留空＝沿用这一段原来的目标；左边<b>这天平均</b>是这一天这个时段的实际数据。</span>" +
               "</span>" +
               "<span class='bp-gl bp-gl-l'>星期</span>" +
               "<span class='bp-gl bp-gl-l' title='这一天在这个时段的平均：消息 · 触发 · 回复 · 回复率'>这天平均</span>" +
               "<span class='bp-gl bp-gl2'>次数/天</span>" +
               "<span class='bp-gl bp-gl2'>概率/条</span>";
        for(var wi = 0; wi < 7; wi++){
          var tv = trs[wi] > 0 ? trs[wi] : (b.tr ? b.tr : "");
          var pv = tps[wi] > 0 ? tps[wi] : (b.tp ? b.tp : "");
          var winfo = wkr ? wkr[wi] : null;
          goal += "<span class='bp-wd" + (wi === todayIdx ? " now" : "") + "'>" + WEEK_LABELS[wi] + "</span>" +
                  "<span class='bp-wdata" + (weekCellEmpty(winfo) ? " none" : "") + "' data-wdat='" + wi + "'>" +
                  esc(weekCellText(winfo)) + "</span>" +
                  "<input type='text' inputmode='numeric' data-trd='" + wi + "' value='" + tv + "' placeholder='-'" +
                  " title='这天想回几次（填了会反算概率）'>" +
                  "<input type='text' inputmode='numeric' data-tpd='" + wi + "' value='" + pv + "' placeholder='-'" +
                  " title='这天每条消息回的概率 %（填了会反算次数）'>";
        }
        goal += "</div>";
      } else {
        goal = "<div class='bp-goal'>" +
               "<span class='bp-gl'>目标回复次数<b>每天</b></span>" +
               "<input type='text' inputmode='numeric' id='bp-tr' value='" + (b.tr ? b.tr : "") + "' placeholder='不设'>" +
               "<span class='bp-gl'>目标回复概率<b>每条消息</b></span>" +
               "<input type='text' inputmode='numeric' id='bp-tp' value='" + (b.tp ? b.tp : "") + "' placeholder='不设'>" +
               "</div>";
      }
      // 用户 m03323：开了星期数据时，这四个「每天平均」已经分散到每一天那一行了，上面不再重复一遍
      var kvHtml = wkOn ? "" : ("<div class='bp-kv'>" +
          "<i>每天平均消息</i><b>" + bpNum(stat && stat.m_day, " 条") + "</b>" +
          "<i>每天触发</i><b>" + bpNum(stat && stat.t_day, " 次") + "</b>" +
          "<i>每天回复</i><b>" + bpNum(stat && stat.r_day, " 次") + "</b>" +
          "<i>平均回复概率</i><b>" + bpNum(stat && stat.reply_rate, "%") + "</b>" +
          "</div>");
      h = "<div class='bp-t'>" + slotTime(b.s) + "–" + slotTime(b.e) + "</div>" +
          kvHtml +
          goal +
          "<div class='bp-note'>目前概率 " + (stat ? (bandShownP(b) + "%") : "暂无数据") +
          "（配置 " + b.v + "%）" +
          // v3.84（用户 m04084 第 2 条）：这一段概率被手工改过，自动调整就停手了——
          // 不说明的话会以为调参坏了（概率一直不动）。
          (stat && stat.manual ? " · 手动接管中，自动调整已暂停" : "") +
          (wkOn ? " · 目标按星期分开设" : "") + "</div>" +
          "<div class='bp-btns'><button type='button' data-bp='cancel'>取消</button>" +
          "<button type='button' class='pri' data-bp='ok'>保存</button></div>";
    }
    if(host && host.classList.contains("bd-edit")){
      h += "<div class='bp-seg'>" + bandRestButton(b, idx) +
        (bandBands.length > 1 ? "<button type='button' class='bp-delete' data-bp='delete'>删除此段</button>" : "") +
        "</div>";
    }
    pop.setAttribute("role", "dialog");
    pop.setAttribute("aria-label", "编辑时段 " + slotTime(b.s) + "–" + slotTime(b.e));
    pop.innerHTML = h;
    // v3.73（用户 m24640 第 7 条）：改成屏幕正中弹出——原来贴着胶囊下方，
    // 段落在曲线底部时卡片会掉到屏幕很下面；加一层遮罩，点外面就收起。
    var mask = document.createElement("div");
    mask.className = "bd-mask";
    mask.id = "bd-mask";
    document.body.appendChild(mask);
    document.body.appendChild(pop);
    if(dyn && wkOn && !(bandStatsData && bandStatsData.week && bandStatsData.week.length)) loadBandStats();
    // v3.72（用户第 1 条）：普通模式改成「改完自动保存」——输入后 300ms 落库，
    // 失焦 / 回车立刻落库；只收 0-100 的整数，框里也回写成夹过的数。
    var autoT = null;
    function stopAuto(){ if(autoT){ clearTimeout(autoT); autoT = null; } }
    function readPopV(){
      var el = pop.querySelector("#bp-v");
      if(!el) return b.v;
      var n = parseInt(String(el.value || "").replace(/[^0-9]/g, ""), 10);
      if(!isFinite(n)) return b.v;
      return Math.max(0, Math.min(100, n));
    }
    function applyPopV(){
      var nv = readPopV();
      var el = pop.querySelector("#bp-v");
      if(el && String(nv) !== String(el.value)) el.value = nv;
      if(nv === b.v) return;
      b.v = nv;
      bandCommit();
      paintBandChart();
    }
    // v3.73（用户 m24640 第 5 条）：休息概率也走「改完自动保存」
    function readRestP(){
      var el = pop.querySelector("#bp-rp");
      if(!el) return null;
      var n = parseInt(String(el.value || "").replace(/[^0-9]/g, ""), 10);
      if(!isFinite(n)) return null;
      return Math.max(0, Math.min(100, n));
    }
    function applyRestP(){
      var nv = readRestP();
      if(nv === null) return;
      var el = pop.querySelector("#bp-rp");
      if(el && String(nv) !== String(el.value)) el.value = nv;
      if(nv === bandRestProb()) return;
      if(configCache) configCache["band_rest_probability"] = nv;
      dirty = true;
      scheduleSave();
      paintBandChart();
    }
    var ri = pop.querySelector("#bp-rp");
    if(ri){
      ri.addEventListener("input", function(){
        var s = String(this.value || "").replace(/[^0-9]/g, "").slice(0, 3);
        if(s !== this.value) this.value = s;
        stopAuto();
        autoT = setTimeout(function(){ autoT = null; applyRestP(); }, 300);
      });
      ri.addEventListener("blur", function(){ stopAuto(); applyRestP(); });
      ri.addEventListener("keydown", function(e){
        if(e.key === "Enter"){ e.preventDefault(); stopAuto(); applyRestP(); closeBandPop(); }
      });
    }
    if(!dyn){
      var vi = pop.querySelector("#bp-v");
      if(vi){
        vi.addEventListener("input", function(){
          var s = String(this.value || "").replace(/[^0-9]/g, "").slice(0, 3);
          if(s !== this.value) this.value = s;
          stopAuto();
          autoT = setTimeout(function(){ autoT = null; applyPopV(); }, 300);
        });
        vi.addEventListener("blur", function(){ stopAuto(); applyPopV(); });
        vi.addEventListener("keydown", function(e){
          if(e.key === "Enter"){ e.preventDefault(); stopAuto(); applyPopV(); closeBandPop(); }
        });
      }
    }
    function commit(ok){
      stopAuto();
      applyRestP();
      if(dyn){
        if(ok){
          if(wkOn){
            // v3.81（用户 m02645 图3）：开了星期数据就按 7 天各存一份（trw / tpw）。
            // 哪天留空 = 那天不设（写 0），后端 _band_day_target 读到 0 会回落到统一的 tr / tp。
            var trw = [], tpw = [], i, n;
            for(i = 0; i < 7; i++){
              n = Math.round(Number((pop.querySelector("input[data-trd='" + i + "']") || {}).value));
              trw.push(isFinite(n) && n > 0 ? Math.min(9999, n) : 0);
              n = Math.round(Number((pop.querySelector("input[data-tpd='" + i + "']") || {}).value));
              tpw.push(isFinite(n) && n > 0 ? Math.max(1, Math.min(100, n)) : 0);
            }
            if(trw.some(function(v){ return v > 0; })) b.trw = trw; else delete b.trw;
            if(tpw.some(function(v){ return v > 0; })) b.tpw = tpw; else delete b.tpw;
          } else {
            // 目标回复次数 / 概率写进段对象的 tr / tp（0 或留空 = 不设）
            var tr = Math.round(Number(pop.querySelector("#bp-tr").value));
            var tp = Math.round(Number(pop.querySelector("#bp-tp").value));
            if(isFinite(tr) && tr > 0) b.tr = Math.min(9999, tr); else delete b.tr;
            if(isFinite(tp) && tp > 0) b.tp = Math.max(1, Math.min(100, tp)); else delete b.tp;
          }
          bandCommit();
          paintBandChart();
        }
      } else {
        // 没有保存按钮：关卡片（点 × / 按 Esc）时把已经改好的值落库
        stopAuto();
        applyPopV();
      }
      closeBandPop();
    }
    pop.addEventListener("click", function(e){
      var t = e.target.closest("[data-bp], [data-moon]");
      if(!t) return;
      var action = t.getAttribute("data-bp");
      commit(action === "ok");
      if(!bandBands || bandBands[idx] !== b) return;
      if(t.hasAttribute("data-moon")){
        toggleBandRest(idx);
        openBandPop(idx, host);
      }else if(action === "delete") deleteBand(idx);
    });
    pop.addEventListener("keydown", function(e){
      if(e.key === "Enter" && e.target.closest("button")) return;
      if(e.key === "Enter"){ e.preventDefault(); commit(true); }
      else if(e.key === "Escape"){ e.preventDefault(); commit(false); }
    });
    var first = pop.querySelector("input");
    if(first && first.focus){ first.focus(); if(first.select) first.select(); }
  }
  // 拖到图外也要停：pointerup 只在模块里注册一次，避免每次重建表单都叠一个监听
  document.addEventListener("pointerup", function(){ bandDrag = null; });
  // v3.71（用户第 2 条前半）：卡片点外面 / 按 Esc 就收起（同样只注册一次，别每次重建表单叠一个）
  document.addEventListener("pointerdown", function(e){
    var pop = document.getElementById("bd-pop");
    if(!pop) return;
    if(pop.contains && pop.contains(e.target)) return;
    closeBandPop();
  }, true);
  document.addEventListener("keydown", function(e){
    if(e.key === "Escape") closeBandPop();
  });
  function bindBandBox(){
    var chart = document.getElementById("bd-chart");
    var list = document.getElementById("bd-list");
    if(!chart || !list) return;
    bandBands = parseBands(bandsRaw());
    bandSel = 0;
    // v3.74（用户 m00024 第 4-e 条）：隐藏划分开关跟着这块图一起绑（切作用范围会整块重建）
    var hideSw = document.getElementById("bd-hide-seg");
    if(hideSw){
      hideSw.checked = !!bandHideSeg;
      hideSw.onchange = function(){ setBandHideSeg(this.checked); paintBandChart(); };
    }
    // v3.75（用户本轮第 2 条）：右上角「曲线」下拉——勾哪条画哪条（默认全勾），
    // 点按钮开合、点别处收起；勾选状态写本地，跟「隐藏划分」一样只是显示偏好。
    var curBtn = document.getElementById("bd-cur-btn");
    var curMenu = document.getElementById("bd-cur-menu");
    if(curBtn && curMenu){
      syncCurMenu();
      curBtn.onclick = function(ev){
        if(ev && ev.stopPropagation) ev.stopPropagation();
        curMenu.hidden = !curMenu.hidden;
      };
      curMenu.onclick = function(ev){ if(ev && ev.stopPropagation) ev.stopPropagation(); };
      Array.prototype.forEach.call(curMenu.querySelectorAll("input[data-cur]"), function(inp){
        inp.onchange = function(){
          setBandShow(this.getAttribute("data-cur"), this.checked);
          paintBandChart();
        };
      });
      document.onclick = function(){ if(curMenu) curMenu.hidden = true; };
    }
    // v3.75（用户本轮第 1 条）：鼠标停在图的哪一格，就在顶上报这一格的两条线读数
    // （7 天累计条数）。隐藏划分之后这条尤其重要——那时整张图只剩曲线。
    // 用户本轮第 2 条：气泡贴着指针走（position:fixed，不受 .bd-chart 的 overflow:hidden 裁剪，
    // 走到图边也不会被切掉一半）。右／下边不够就翻到指针另一侧。
    function placeTip(tip, cx, cy){
      var w = tip.offsetWidth || 120, h = tip.offsetHeight || 20;
      var lx = cx + 14, ly = cy + 16;
      if(lx + w > window.innerWidth - 6) lx = cx - w - 14;
      if(ly + h > window.innerHeight - 6) ly = cy - h - 12;
      tip.style.left = Math.max(4, lx) + "px";
      tip.style.top = Math.max(4, ly) + "px";
    }
    // 用户本轮第 1 条：开划分时读「这一段」的合计（段的时间范围 + 用户／bot 条数 + 这一段的目标概率），
    // 只有把划分藏起来、整张图只剩曲线时，才退回按 30 分钟一格的读数。
    function bandAtSlot(slot){
      if(!bandBands) return null;
      for(var i = 0; i < bandBands.length; i++){
        var b = bandBands[i];
        if(slot >= b.s && slot < b.e) return b;
      }
      return null;
    }
    function bandTipAt(clientX, clientY){
      var tip = document.getElementById("bd-tip");
      if(!tip) return;
      var rect = chart.getBoundingClientRect();
      if(!rect.width){ tip.hidden = true; return; }
      var x = Math.max(0, Math.min(rect.width - 0.01, clientX - rect.left));
      var slot = Math.min(BAND_SLOTS - 1, Math.floor(x / rect.width * BAND_SLOTS));
      var seg = bandHideSeg ? null : bandAtSlot(slot);
      var txt;
      if(seg){
        var su = 0, sb = 0;
        for(var k = seg.s; k < seg.e; k++){
          su += (bandSlots && bandSlots[k]) || 0;
          sb += (bandBotSlots && bandBotSlots[k]) || 0;
        }
        txt = "<b>" + slotTime(seg.s) + "–" + slotTime(seg.e) + "</b>";
        if(bandShow.u) txt += " · 用户 " + su + " 条";
        if(bandShow.b) txt += " · bot " + sb + " 条";
        // v4.90（用户 m01875 第 2 条）：休息段只按休息概率回，段概率对它完全不起作用，
        // 悬停还写「概率 10%」会让人以为点进去改的是段概率。
        txt += (seg.rest ? " · 休息概率 " : " · 概率 ") + bandShownP(seg) + "%";
      } else {
        var u = (bandSlots && bandSlots[slot]) || 0;
        var b = (bandBotSlots && bandBotSlots[slot]) || 0;
        txt = "<b>" + slotTime(slot) + "–" + slotTime(slot + 1) + "</b>";
        if(bandShow.u) txt += " · 用户 " + u + " 条";
        if(bandShow.b) txt += " · bot " + b + " 条";
      }
      tip.innerHTML = txt;
      tip.hidden = false;
      placeTip(tip, clientX, clientY == null ? rect.top + 20 : clientY);
    }
    // v3.70（用户 m21533 第 4 条）：在指针位置切一刀（按 30 分钟格取整）。
    function cutBandAt(clientX){
      if(!bandBands) return false;
      var rect = chart.getBoundingClientRect();
      if(!rect.width) return false;
      var pos = Math.round((clientX - rect.left) / rect.width * BAND_SLOTS);
      pos = Math.max(1, Math.min(BAND_SLOTS - 1, pos));
      for(var i = 0; i < bandBands.length; i++){
        var b = bandBands[i];
        if(b.s < pos && pos < b.e){
          if(b.e - b.s < 2) return false;      // 已经只有一格，切不出两段
          // 两个子段沿用原概率、休息标记和已保存的调参目标。
          bandBands.splice(i, 1, Object.assign({}, b, {e:pos}), Object.assign({}, b, {s:pos}));
          bandSel = i + 1;
          bandCommit();
          paintBandChart();
          return true;
        }
      }
      return false;
    }
    // v3.71（用户第 2 条前半）：小刀只在指针贴到格线（±6px）时才出现——那时才画竖虚线、
    // 点下去才切分；指针在段中间时是普通箭头，点一下只选中这一段。格线像素位置 = 槽位 / 48 × 宽度。
    var BAND_EDGE_PX = 6;
    // v3.74（用户 m00024 第 4-a 条）：v3.72 那条「光标还得纵向落在概率横线上下 14 像素内」的限制撤掉——
    // 概率线常贴在图表顶部，用户在图表中下部贴格线根本触发不了，看着就是「小刀怎么点都不切」。
    // 现在只看横向离格线多远。
    function bandSlotAt(clientX){
      var rect = chart.getBoundingClientRect();
      if(!rect.width) return null;
      var x = clientX - rect.left;
      var px = rect.width / BAND_SLOTS;          // 一格（30 分钟）的像素宽
      var slot = Math.max(0, Math.min(BAND_SLOTS, Math.round(x / px)));
      // 已有分界不可再切；小屏缩窄吸附范围，给短段本身留出编辑落点。
      var band = bandAtSlot(slot), dist = Math.abs(x - slot * px);
      if(!band || band.s === slot || dist > px / 4) return null;
      return { slot: slot, dist: dist };
    }
    function moveCut(clientX){
      var cut = document.getElementById("bd-cut");
      if(!cut) return;
      // 隐藏划分时没有段可切，也不该冒出小刀
      if(bandHideSeg){ cut.hidden = true; chart.classList.remove("near-edge"); return; }
      var hit = bandSlotAt(clientX);
      if(!hit){ chart.classList.remove("near-edge"); cut.hidden = true; return; }
      var near = (hit.dist <= BAND_EDGE_PX) && hit.slot > 0 && hit.slot < BAND_SLOTS;
      chart.classList.toggle("near-edge", near);
      if(!near){ cut.hidden = true; return; }
      cut.hidden = false;
      cut.style.left = (hit.slot / BAND_SLOTS * 100) + "%";
    }
    // v3.74（用户 m00024 第 4-a 条）：pointerdown 里原来会 paintBandChart() 选中这一段——重绘把
    // 刚按下的元素从 DOM 里换掉，浏览器就不再派发 click，于是「贴格线点一下切开」永远走不到。
    // 现在按下只记下选中哪一段，重绘留到 click 里做。
    // 另外原来 pointerdown 设了 bandDrag 却没人清：拖过一次分界之后 bandDrag 一直是数字，
    // 鼠标再动都走拖动分支，小刀再也不出现——这也是「小刀点了没反应」的一半原因。
    var bandJustDragged = false;
    chart.onpointerdown = function(e){
      if(e.target.closest(".bd-tag")) return;
      // v3.73（用户 m24640 第 5 条）：月亮是按钮，别让它顺手选中段或切分
      if(e.target.closest(".bd-moon")) return;
      // v4.90（用户 m01875 第 2 条）：垃圾桶是按钮，别让它顺手选中段
      if(e.target.closest(".bd-del")) return;
      bandJustDragged = false;
      var hd = e.target.closest("[data-edge]");
      if(hd){ bandDrag = Number(hd.getAttribute("data-edge")); e.preventDefault(); return; }
      var f = e.target.closest("[data-seg]");
      if(f) bandSel = Number(f.getAttribute("data-seg"));
    };
    // 松手：只有真的拖过分界才把这一次点击当成「拖动」，否则仍然是一次点击
    chart.onpointerup = function(){
      bandJustDragged = !!bandDrag;
      bandDrag = null;
    };
    chart.onpointercancel = function(){ bandDrag = null; bandJustDragged = false; };
    // v3.68（用户 m20632 第 8 条①）：拖动不再夹在相邻两根分界之间——拖过头就把中间那段整段并掉。
    // 想划出「23:00–09:00」这种大连段，靠的就是能把分界拖过已有的一根。
    chart.onpointermove = function(e){
      // v3.75（用户本轮第 1 条）：先更新顶部读数（跟拖动 / 小刀互不影响）
      bandTipAt(e.clientX, e.clientY);
      // 没在拖分界时：跟着指针画那条竖虚线（提示「在这儿切开」）
      if(!bandDrag){ moveCut(e.clientX); return; }
      if(!bandBands) return;
      var rect = chart.getBoundingClientRect();
      if(!rect.width) return;
      var pos = Math.round((e.clientX - rect.left) / rect.width * BAND_SLOTS);
      pos = Math.max(1, Math.min(BAND_SLOTS - 1, pos));
      var i = bandDrag;
      if(!bandBands[i - 1] || !bandBands[i]) return;
      // 往右拖越过下一根分界：被吞掉的那段并进前一段（保住前一段的概率）
      while(i < bandBands.length - 1 && pos >= bandBands[i].e){
        bandBands[i - 1].e = bandBands[i].e;
        bandBands.splice(i, 1);
        if(!bandBands[i] || !bandBands[i - 1]){ bandDrag = null; bandCommit(); paintBandChart(); return; }
      }
      // 往左拖越过上一根分界：前一段被吞进当前这段
      while(i > 1 && pos <= bandBands[i - 1].s){
        bandBands[i].s = bandBands[i - 1].s;
        bandBands.splice(i - 1, 1);
        i -= 1;
      }
      if(!bandBands[i - 1] || !bandBands[i]) return;
      if(bandBands[i - 1].e === pos && bandBands[i].s === pos) return;
      bandBands[i - 1].e = pos;
      bandBands[i].s = pos;
      bandDrag = i;
      bandCommit();
      paintBandChart();
    };
    chart.onclick = function(e){
      // 点概率胶囊＝弹卡片（改概率 / 看这一段的时段统计）；点段中间＝只选中这一段；
      // 点在格线上（小刀已经出现）＝在那儿切一刀。
      var mn = e.target.closest(".bd-moon");
      if(mn){
        var mi = Number(mn.getAttribute("data-moon"));
        var keepFocus = mn.matches(":focus-visible");
        toggleBandRest(mi);
        var next = chart.querySelector(".bd-moon[data-moon='" + mi + "']");
        if(keepFocus && next) next.focus({preventScroll:true});
        return;
      }
      var dl = e.target.closest(".bd-del");
      if(dl){ deleteBand(Number(dl.getAttribute("data-del"))); return; }
      var tg = e.target.closest(".bd-tag");
      if(tg){ openBandPop(Number(tg.getAttribute("data-seg")), tg); return; }
      // v3.74（用户 m00024 第 4-a 条）：先判「是不是贴住格线要切一刀」。这里不再要求
      // e.target.closest("[data-seg]")——格线位置常常被分界手柄 / 概率胶囊 / 段缝盖住，
      // 原来那句 if(!f) return 直接就把切分挡掉了（这就是「小刀显示着、点了一点反应都没有」）。
      // bandJustDragged：刚拖完分界的那一下不算切分。
      if(!bandJustDragged && !bandHideSeg){
        var hit = bandSlotAt(e.clientX);
        if(hit && hit.dist <= BAND_EDGE_PX && hit.slot > 0 && hit.slot < BAND_SLOTS){
          cutBandAt(e.clientX);
          return;
        }
      }
      var editor = e.target.closest(".bd-edit");
      if(editor && (!bandJustDragged || e.detail === 0)){
        openBandPop(Number(editor.getAttribute("data-edit")), editor);
        return;
      }
      var f = e.target.closest("[data-seg]");
      if(!f) return;
      bandSel = Number(f.getAttribute("data-seg"));
      paintBandChart();
    };
    chart.onpointerleave = function(){
      var cut = document.getElementById("bd-cut");
      if(cut) cut.hidden = true;
      var tip = document.getElementById("bd-tip");
      if(tip) tip.hidden = true;
      chart.classList.remove("near-edge");
      // 拖到图外松手时 pointerup 收不到，这里兜一下，别让 bandDrag 一直挂着
      bandDrag = null;
    };
    list.onclick = null;   // 列表只剩那行注释，没有可点的东西了
    paintBandChart();
    // v3.71（用户第 7 条）：曲线下面那行动态调整跟着一起画（切作用范围会整块重建表单）
    renderAdaptiveRow();
  }

  function closeAdminForm(form){
    if(!form) return;
    form.hidden = true;
    var add = form.parentNode && form.parentNode.querySelector(".chip-add");
    if(add) add.hidden = false;
  }
  document.getElementById("settings").addEventListener("keydown", function(e){
    var t = e.target;
    if(t && t.classList && (t.classList.contains("ad-name") || t.classList.contains("ad-qq"))){
      if(e.key === "Escape"){ e.preventDefault(); closeAdminForm(adminFormOf(t)); return; }
      if(e.key !== "Enter") return;
      e.preventDefault();
      adminCommit(adminFormOf(t));
      return;
    }
    if(!t || !t.classList || !t.classList.contains("chip-in")) return;
    if(e.key === "Escape"){ e.preventDefault(); closeChipInput(t); return; }
    if(e.key !== "Enter") return;
    e.preventDefault();
    var v = (t.value || "").trim();
    if(!v) return;
    var chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = v;
    var b = document.createElement("b");
    b.setAttribute("data-del", "1");
    b.textContent = "×";
    chip.appendChild(b);
    // 插到「+」按钮之前：新加的外号排在列表末尾，加号始终跟在最后一个胶囊后面
    var addBtn = t.parentNode.querySelector(".chip-add");
    t.parentNode.insertBefore(chip, addBtn || t);
    t.value = "";
    closeChipInput(t);
    dirty = true;
    scheduleSave();
  });
  // 输入框失焦且没填东西就收起，别把空框留在页面上
  document.getElementById("settings").addEventListener("focusout", function(e){
    var t = e.target;
    // v3.51（用户 m07385 第 4 条）：管理员浮层同理——点别处、一个字都没填就收起来；
    // 填了一半的留着（人可能只是去复制个 QQ 号再回来）。
    if(t && t.classList && (t.classList.contains("ad-name") || t.classList.contains("ad-qq"))){
      var frmF = adminFormOf(t);
      setTimeout(function(){
        if(!frmF || !document.body.contains(frmF)) return;
        var ae = document.activeElement;
        if(ae && frmF.contains(ae)) return;
        var n0 = frmF.querySelector(".ad-name"), q0 = frmF.querySelector(".ad-qq");
        var nv = (n0 && n0.value ? n0.value : "").trim(), qv = (q0 && q0.value ? q0.value : "").trim();
        if(!nv && !qv) closeAdminForm(frmF);
      }, 120);
      return;
    }
    if(!t || !t.classList || !t.classList.contains("chip-in")) return;
    setTimeout(function(){ if(!(t.value || "").trim()) closeChipInput(t); }, 120);
  });
  document.getElementById("settings").addEventListener("click", function(e){
    if(e.target && e.target.getAttribute && e.target.getAttribute("data-add")){
      openChipInput(e.target.parentNode);
      return;
    }
    if(e.target && e.target.getAttribute && e.target.getAttribute("data-del")){
      var chip = e.target.parentNode;
      if(chip && chip.classList.contains("chip")){ chip.remove(); dirty = true; scheduleSave(); }
    }
    // v3.50（用户 m06761 第 7 条）：管理员胶囊的三件事都走 a 前缀的钩子
    // （data-aadd / data-aok / data-adel），免得跟上面外号那套 data-add / data-del 抢。
    if(e.target && e.target.getAttribute && e.target.getAttribute("data-aadd")){
      var boxA = e.target.parentNode, frmA = boxA && boxA.querySelector(".adform");
      if(frmA){
        frmA.hidden = false;
        e.target.hidden = true;
        var ne0 = frmA.querySelector(".ad-name");
        try{ if(ne0) ne0.focus(); }catch(err){}
      }
      return;
    }
    if(e.target && e.target.getAttribute && e.target.getAttribute("data-aok")){
      var frmB = adminFormOf(e.target);
      if(!frmB) frmB = e.target.parentNode && adminFormOf(e.target.parentNode);
      adminCommit(frmB);
      return;
    }
    // v3.51（用户 m07385 第 4 条）：浮层右上角的 ×，点一下收起，什么都不加。
    if(e.target && e.target.getAttribute && e.target.getAttribute("data-acancel")){
      var frmC = adminFormOf(e.target);
      if(!frmC) frmC = e.target.parentNode && adminFormOf(e.target.parentNode);
      closeAdminForm(frmC);
      return;
    }
    if(e.target && e.target.getAttribute && e.target.getAttribute("data-adel")){
      var chipA = e.target.parentNode;
      var ai = (chipA && chipA.getAttribute) ? chipA.getAttribute("data-ai") : null;
      if(ai == null) return;
      var idxA = parseInt(ai, 10);
      var lstA = adminList();
      if(isFinite(idxA) && idxA >= 0 && idxA < lstA.length){ lstA.splice(idxA, 1); adminSync(lstA); }
      return;
    }
  });
  document.getElementById("hidden-list").addEventListener("click", function(e){
    var b = e.target.closest ? e.target.closest("[data-show]") : null;
    if(!b) return;
    post(API + "/session-show?sid=" + encodeURIComponent(b.getAttribute("data-show")))
      .then(function(){ loadHidden(true); })
      .catch(function(err){ mdAlert("恢复失败：" + err.message); });
  });

  document.getElementById("btn-reset").onclick = resetOverrides;
  // v3.93（用户 m07570 图8）：恢复默认只作用当前页，先问一声再动。
  document.getElementById("btn-pagedefault").onclick = async function(){
    var nm = pageTitle(curPage);
    // 2026-11-18（J，用户 m12610）：说明别挂在 title 上（用户不看悬浮），点的时候在确认框里说清楚——
    // 这一页只重置设置项，提示词正文要用编辑器里那个「恢复默认」。
    var ok = await mdConfirm("把「" + nm + "」这一页的设置项全部恢复默认值？\n" +
                             "提示词正文不在这里重置，要用编辑器里的「恢复默认」。",
                             {danger: true, ok: "恢复"});
    if(!ok) return;
    var res = resetPageDefaults();
    var msg = document.getElementById("set-msg");
    if(!res.done){
      if(msg) msg.textContent = "这一页没有可恢复的默认值";
      return;
    }
    // 摘要要等保存回包之后再写：saveSettings 成功时会把这一行换成「已自动保存 N 项覆盖」，
    // 用户只看到覆盖数，还以为恢复默认没生效（用户 m09483 就是这么被绕进去的）。
    resetNote = res.changed.length
      ? ("已恢复默认 " + res.done + " 项（" + res.changed.length + " 项有变化）")
      : ("已恢复默认 " + res.done + " 项（本来就是默认值）");
    if(msg) msg.textContent = resetNote;
  };
  // v3.67（用户 m20117 第 6 条）：点顶部卡片 = 换作用范围（原来那个下拉框的 onchange 就是这段）。
  document.getElementById("set-cards").addEventListener("click", async function(e){
    var b = (e.target && e.target.closest) ? e.target.closest(".scard") : null;
    if(!b) return;
    var sid = b.getAttribute("data-sid") || "";
    if(sid === (scopeSid || "")) return;
    // 改了没保存就切走 = 静默丢改动，得先问一声（审查 bug）
    if(dirty && !(await mdConfirm("有改动还没存完，切走就丢了。继续吗？"))) return;
    scopeSid = sid;
    settingsScopeChanged();
    cacheScopeSid = sid;       // 缓存记录页跟着看同一个作用范围
    dirty = false;
    document.getElementById("set-msg").textContent = "";
    renderScopeOptions();      // 先把高亮挪过去，别等接口回来才动
    loadSettings();
  });
  // v3.71（用户 m23596 第 4 条）：原来这里一律弹「确定离开？」——用户点确认后，
  // 防抖里那次保存就跟着页面一起没了，回来看到开关弹回去。现在先补发（keepalive），
  // 补发成功就放行；真发不出去才拦。
  window.addEventListener("pagehide", function(){ flushPendingSave(); });
  window.addEventListener("beforeunload", function(e){
    var ordinarySaved = flushPendingSave();
    if(!ppHasDrafts() && ordinarySaved) return;
    e.preventDefault();
    e.returnValue = "";
  });
  // G1：离开设置页（或 iframe 被销毁）立刻中止所有在途请求并清掉延迟 timer。
  // 放在保存补发监听之后注册：keepalive 的补发不被这里影响，其余旧请求不再排队。
  function mdLeaveAbortAll(){
    try{ mdAbortAll(); }catch(e){}
    if(ppWarmTimer){ clearTimeout(ppWarmTimer); ppWarmTimer = 0; }
  }
  window.addEventListener("pagehide", mdLeaveAbortAll);
  window.addEventListener("beforeunload", mdLeaveAbortAll);
  // v3.69（用户 m21003 第 1 条）：和首页对称，撤掉「打开中…」＋变淡＋40ms 延迟，直接跳。
  document.getElementById("btn-home").onclick = async function(){
    if(ppHasDrafts() && !(await mdConfirm("还有未保存的提示词或工具定义。离开将丢失草稿，确定继续？",{danger:true,ok:"离开并放弃草稿"}))) return;
    flushPendingSave();   // v3.71：先把还没提交的改动补发出去，再跳
    try{ localStorage.setItem("mdp_page", "home"); }catch(x){}
    location.href = "/page/plugin/" + encodeURIComponent(PLUGIN_ID) + "/decision-log/";
  };
  // 用户 m29525 第 3 条：head 里早到的「首页」点击只排队，正式 onclick 绑好后补发一次。
  if(window.__mdpTakePendingHome && window.__mdpTakePendingHome()){
    setTimeout(function(){ try{ document.getElementById("btn-home").click(); }catch(x){} }, 0);
  }
  // 用户 m19731：设置页也能直接重载，不用切回首页再点。走的是首页那个 POST /reload。
  document.getElementById("btn-reload").onclick = async function(){
    var b = this;
    if(b.disabled) return;
    b.disabled = true;
    try{
      flushPendingSave();   // 先把防抖里还没提交的改动补发出去，再重载
      var r = await mdFetch(CORE + "/reload", {method: "POST", credentials: "same-origin"});
      if(!r.ok) throw new Error("HTTP " + r.status);
      setSub("已重载，正在刷新…");
      setTimeout(function(){ location.reload(); }, 600);
    }catch(e){
      mdAlert("重载失败：" + (e && e.message ? e.message : e));
    }finally{
      b.disabled = false;
    }
  };

  window.addEventListener("message", function(e){
    var d = e.data;
    if(!d || d.channel !== CHANNEL) return;
    // 只认外层窗口发来的消息（审查报告）：原来只比对 channel 字串，同源页面里
    // 任何窗口都能改主题。e.source 判父窗口在反代/sandbox 下也稳。
    if(e.source && e.source !== parent) return;
    if(d.kind === "context" && d.context){
      var th = d.context.isDark ? "dark" : "light";
      document.documentElement.setAttribute("data-theme", th);
      try{ localStorage.setItem("mdp_theme", th); }catch(x){}
    }
  });
  try { parent.postMessage({channel: CHANNEL, kind: "ready"}, "*"); } catch(err) {}

  try {
    var qs = new URLSearchParams(location.search);
    scopeSid = qs.get("sid") || "";
  } catch(err) { scopeSid = ""; }
  // 刷新恢复到提示词页（pg-prompt / prompt_dm）时，地址栏里的会话若不属于这一侧，
  // 先拨回该页全局再 loadSettings()，免得拿错作用域读配置。
  ppNormalizeScopeForPage(curPage);
  // 用户 m24700 第 ③⑤ 条：设置页顶部一行——宿主版本、七项兼容探测、私有补丁装了几个。
  // 全部通过时安静一行；有跳过项就变琥珀色，名字直接写出来，明细挂在 title 上。
  // 用户 m30814 第 7 项：首帧渲染挪到 index.html 里 compat-bar 后面那段内联脚本（window.__mdpCompat）——
  // 有上次结果就同步画出来，没有就保持隐藏，不再先闪「正在检查宿主状态…」。
  // 这里 /health 的请求时机和失败处理不变：还是启动时 get(API + "/health")，
  // 成功交给 renderLive() 刷新并写缓存，失败交给 renderError() 显示原来那句错误。
  function loadCompatBar(){
    var bar = document.getElementById("compat-bar");
    if(!bar) return;
    var cache = window.__mdpCompat;
    get(API + "/health").then(function(d){
      if(cache) cache.renderLive(bar, d);
    }).catch(function(){
      if(cache) cache.renderError(bar);
    });
  }

  /* PP_SMOOTH_BEGIN */
  // 用户 m2364：提示词页内置的滚动区，一格滚轮在 Chrome 里是「一次性瞬移」，慢慢滚也像闪过去。
  // 这里把整格滚轮换成一小段缓动；触控板那种小 delta 仍直接落位，保持跟手。
  // G11：提示词页左右两栏（.pp-left-body / .pp-left / .pp-right / .pp-blocks / .psegbox）
  // 以及工具清单面板（.pm-tools-panel）全部交还浏览器原生硬件加速滚动——wheel 一旦
  // preventDefault 再 rAF 写 scrollTop，合成线程就被拽回主线程，小滚轮还会闪现跳滚。
  // 这里只留「测试弹窗 / 自定义模板列表」这类独立浮层仍用缓动。
  var PP_SMOOTH_HOSTS = ".pp-test,.ptpl-list";
  var PP_SMOOTH_EASE = 0.32;
  var PP_SMOOTH_SNAP = 0.5;
  function ppSmoothDelta(ev, box){
    var dy = Number(ev && ev.deltaY) || 0;
    if(ev && ev.deltaMode === 1) dy *= 16;
    else if(ev && ev.deltaMode === 2) dy *= (box && box.clientHeight) || 400;
    return dy;
  }
  function ppSmoothTarget(cur, delta, max){
    if(!(max > 0)) return 0;
    var t = (Number(cur) || 0) + (Number(delta) || 0);
    if(t < 0) t = 0;
    if(t > max) t = max;
    return t;
  }
  function ppSmoothNext(cur, target, k){
    var c = Number(cur) || 0, t = Number(target) || 0;
    var n = c + (t - c) * (Number(k) || PP_SMOOTH_EASE);
    if(Math.abs(t - n) < PP_SMOOTH_SNAP) return t;
    return n;
  }
  function ppSmoothAnimating(cur, target){
    return Math.abs((Number(target) || 0) - (Number(cur) || 0)) >= PP_SMOOTH_SNAP;
  }
  function ppSmoothBoxOf(node){
    var el = node;
    while(el && el !== document.body){
      if(el.nodeType === 1){
        var tag = el.tagName;
        if(tag === "TEXTAREA" || tag === "SELECT"){
          // 自带滚动条的输入控件还能滚就交给浏览器，滚不动才继续往上找容器
          if(el.scrollHeight - el.clientHeight > 4) return null;
          el = el.parentElement;
          continue;
        }
        if(el.matches && el.matches(PP_SMOOTH_HOSTS)){
          return (el.scrollHeight - el.clientHeight > 4) ? el : null;
        }
      }
      el = el.parentElement;
    }
    return null;
  }
  function bindPpSmoothScroll(){
    var states = new WeakMap();
    document.addEventListener("wheel", function(ev){
      if(ev.defaultPrevented || ev.ctrlKey || !ev.deltaY) return;
      var box = ppSmoothBoxOf(ev.target);
      if(!box) return;
      var dy = ppSmoothDelta(ev, box);
      if(!dy) return;
      var max = box.scrollHeight - box.clientHeight;
      var st = states.get(box);
      var base = (st && st.raf) ? st.target : box.scrollTop;
      var target = ppSmoothTarget(base, dy, max);
      if(Math.abs(target - base) < 1) return;   // 到头了：不拦，交给外层或整页
      if(ev.preventDefault) ev.preventDefault();
      // G11：删掉 <24px 直接写 scrollTop 的硬跳分支——触控板 / 精滚的小 delta 跟整格
      // 走同一条浮点缓动（requestAnimationFrame 逐帧靠近目标），不再瞬移也不再跳累计终点。
      if(!st){ st = {target: target, raf: 0, last: null}; states.set(box, st); }
      st.target = target;
      if(st.raf) return;
      st.last = box.scrollTop;
      var step = function(){
        var s = states.get(box);
        if(!s) return;
        var cur = box.scrollTop;
        if(s.last !== null && Math.abs(cur - s.last) > 2){ s.raf = 0; s.last = cur; return; }  // 别人滚了，让位
        if(!ppSmoothAnimating(cur, s.target)){ box.scrollTop = s.target; s.last = s.target; s.raf = 0; return; }
        var nv = ppSmoothNext(cur, s.target, PP_SMOOTH_EASE);
        box.scrollTop = nv;
        var got = box.scrollTop;
        // 浏览器把 scrollTop 取整时最后几像素写不进去，直接落到目标，别原地空转
        if(Math.abs(got - cur) < PP_SMOOTH_SNAP){ box.scrollTop = s.target; s.last = s.target; s.raf = 0; return; }
        s.last = got;
        s.raf = requestAnimationFrame(step);
      };
      st.raf = requestAnimationFrame(step);
    }, {passive: false});
    document.addEventListener("mousedown", function(ev){
      var box = ppSmoothBoxOf(ev.target);
      if(!box) return;
      var st = states.get(box);
      if(st) st.target = box.scrollTop;
    }, true);
  }
  // 用户 m33527：「保护同轮消息」开关左侧的「示例」按钮。只读动画，不改设置。
  function turnDemoHtml(){
    return (
      "<div class='dlg turn-demo-dlg' role='dialog' aria-modal='true' aria-label='同轮保护示例'>" +
        "<h3>同轮保护 · 示例</h3>" +
        "<p class='tdemo-sub'>同一个人连着说的 3 条消息算「一轮」。裁切保留 20 条时，切点正好落在这轮中间——</p>" +
        "<div class='tdemo' data-on='0'>" +
          "<div class='tdemo-top'><span class='tdemo-badge'>关</span><span class='tdemo-top-txt'></span></div>" +
          "<div class='tdemo-box'>" +
            "<div class='tdemo-cut'><span>裁切线</span></div>" +
            "<div class='tdemo-msg tdemo-m1'><i>18:47</i>新模型国际版上了，免费</div>" +
            "<div class='tdemo-msg tdemo-m2'><i>18:47</i>国内 0.1 倍率，比 DS 便宜 0.01</div>" +
            "<div class='tdemo-msg tdemo-m3'><i>18:47</i>但没闲时</div>" +
          "</div>" +
          "<div class='tdemo-ft tdemo-ft-off'>被切掉 2 条，只留下 1 条</div>" +
          "<div class='tdemo-ft tdemo-ft-on'>3 条一起留下</div>" +
        "</div>" +
        "<p class='tdemo-tip'>开关关着：照旧按切点裁，这一轮被拆开。开关开着：切点挪到这一轮开头，整轮留下；如果整轮太大，会整轮走或退回原切点。</p>" +
        "<div class='dlg-btns'><button type='button' data-act='replay'>重播</button>" +
          "<button type='button' class='pri' data-act='ok'>知道了</button></div>" +
      "</div>");
  }
  function turnDemoOpen(){
    var old = document.querySelector(".turn-demo-mask");
    if(old && old.parentNode) old.parentNode.removeChild(old);
    var mask = document.createElement("div");
    mask.className = "mask turn-demo-mask";
    mask.innerHTML = turnDemoHtml();
    document.body.appendChild(mask);

    var box = mask.querySelector(".tdemo");
    var cut = mask.querySelector(".tdemo-cut");
    var badge = mask.querySelector(".tdemo-badge");
    var topTxt = mask.querySelector(".tdemo-top-txt");
    var m1 = mask.querySelector(".tdemo-m1");
    var m3 = mask.querySelector(".tdemo-m3");
    var timer = null, step = 0;
    function paint(){
      var on = step % 2 === 1;
      box.setAttribute("data-on", on ? "1" : "0");
      badge.textContent = on ? "开" : "关";
      topTxt.textContent = on ? "切点挪到这一轮开头：3 条一起留下" : "切点落在这轮中间：3 条被拆成 2 + 1";
      cut.style.top = ((on ? m1.offsetTop : m3.offsetTop) - 5) + "px";
    }
    function stop(){ if(timer){ clearInterval(timer); timer = null; } }
    function start(){ stop(); step = 0; paint(); timer = setInterval(function(){ step++; paint(); }, 2600); }
    start();
    function close(){
      stop();
      document.removeEventListener("keydown", onkey, true);
      if(mask.parentNode) mask.parentNode.removeChild(mask);
    }
    function onkey(e){ if(e.key === "Escape"){ e.preventDefault(); close(); } }
    document.addEventListener("keydown", onkey, true);
    mask.addEventListener("click", function(e){
      if(e.target === mask){ close(); return; }
      var b = e.target.closest ? e.target.closest("button") : null;
      if(!b) return;
      var act = b.getAttribute("data-act");
      if(act === "replay"){ start(); return; }
      if(act === "ok"){ close(); }
    });
  }
  document.addEventListener("click", function(e){
    var b = e.target && e.target.closest ? e.target.closest("[data-turn-demo]") : null;
    if(b){ e.preventDefault(); turnDemoOpen(); }
  });

  // ===== v36（用户 m39593）去噪/保护/裁切优化示例：真实群聊脱敏素材 + 动态机器人昵称 + 长示例大弹窗 =====
  var CND_KEYS = ["protect_tool_groups", "protect_turn_messages", "keep_assistant_enabled",
                  "trim_link_cards", "trim_forward_messages", "trim_image_messages", "trim_sticker_messages",
                  "trim_optimizations"];
  var CND_TITLES = {
    protect_tool_groups: "保护工具", protect_turn_messages: "保护同轮消息",
    keep_assistant_enabled: "保留决策注记", trim_link_cards: "裁切视频卡片",
    trim_forward_messages: "裁切转发消息", trim_image_messages: "裁切图片消息",
    trim_sticker_messages: "裁切表情图片", trim_optimizations: "裁切优化"
  };
  function cndBotName(){
    var s = "";
    try{
      var inp = document.querySelector("#settings input[data-k='bot_name']");
      if(inp && typeof inp.value === "string") s = inp.value.trim();
    }catch(err){}
    if(!s && configCache) s = String(configCache.bot_name || "").trim();
    return s || "机器人";
  }
  function cndFillBot(s){
    return String(s == null ? "" : s).split("{bot}").join(cndBotName());
  }
  function cndEsc(s){ return esc(cndFillBot(s)); }

  // 普通示例：素材取自最近真实群聊记录，经昵称/编号/链接/隐私脱敏并轻度改写；机器人名字用 {bot} 动态填。
  var CND_DEMOS = {
    protect_tool_groups: {
      title: "保护工具",
      intro: "裁切点落在工具调用这一组上时——下面用的是真实群聊里「找回引用」的工具往返。",
      rows: [
        { t: "12:00", who: "甲：", text: "有人@{bot}，说在现实里见过同款", offKept: 1, onKept: 1 },
        { t: "12:00", who: "{bot}：", text: "🔧 调用工具「找回引用」", tag: "工具调用", tone: "muted", offKept: 0, onKept: 1 },
        { t: "12:00", who: "工具：", text: "找不到这条引用（编号已打码），可能已经被清理了", tag: "工具结果", tone: "muted", offKept: 1, onKept: 1 },
        { t: "12:01", who: "{bot}：", text: "居然真有一模一样的，在哪儿见到的？", tag: "实际回复", tone: "ok", offKept: 1, onKept: 1 },
        { t: "12:01", who: "乙：", text: "这个叙事还挺有意思", offKept: 1, onKept: 1 }
      ],
      offBadge: "假设关", onBadge: "开·锁定",
      offTop: "假设没有保护：切点落在工具组上，留下半截记录",
      onTop: "开（锁定）：调用和结果成对留下，不会只剩半截",
      offFt: "没有保护：工具调用被单独摘掉，只剩一条没有调用的工具结果",
      onFt: "开（锁定）：工具调用和结果一起留下；落在切点外时也整组一起走",
      tip: "「保护工具」现在固定开着、关不掉，「假设关」只是示意没有保护会怎样。它管的是整条裁切：切点避开工具组，开头悬空的工具调用 / 结果会被清掉，模型不会看到半截工具记录。"
    },
    keep_assistant_enabled: {
      title: "保留决策注记",
      intro: "裁切前先看旧注记：只裁旧的决策注记，实际回复一直保留。",
      rows: [
        { t: "15:23", who: "甲：", text: "这工具更新一次就要重登一次", offKept: 1, onKept: 1 },
        { t: "15:24", who: "{bot}：", text: "决策注记 · 建议回复（吐槽更新后要重登）", tag: "旧注记 1", tone: "bad", offKept: 1, onKept: 0 },
        { t: "15:24", who: "{bot}：", text: "这也太不省心了，连登录状态都存不住吗。", tag: "实际回复 · 保留", tone: "ok", offKept: 1, onKept: 1 },
        { t: "15:26", who: "乙：", text: "这工具现在用量涨得也太快了吧，开个机器人一天能消耗大几百", offKept: 1, onKept: 1 },
        { t: "15:59", who: "{bot}：", text: "决策注记 · 建议不回（群里在连发图片表情，没文字话头）", tag: "旧注记 2", tone: "bad", offKept: 1, onKept: 0 },
        { t: "16:01", who: "丙：", text: "新模型看着还行", offKept: 1, onKept: 1 },
        { t: "16:01", who: "{bot}：", text: "决策注记 · 建议回复（新模型讨论，话题明确可接）", tag: "最近注记", tone: "ok", offKept: 1, onKept: 1 },
        { t: "16:03", who: "{bot}：", text: "确实，比上一代强太多了，细节规整了不少。", tag: "实际回复 · 保留", tone: "ok", offKept: 1, onKept: 1 },
        { t: "16:10", who: "{bot}：", text: "决策注记 · 建议不回（只有一张图，没有文字话头）", tag: "最近注记", tone: "ok", offKept: 1, onKept: 1 }
      ],
      offBadge: "关", onBadge: "开",
      offTop: "关：不去噪，4 个决策注记都留在窗口里",
      onTop: "开：只留最近 2 个决策注记，更早的 2 个摘掉，实际回复都保留",
      offFt: "关：4 个注记和所有聊天回复都还在",
      onFt: "开：旧的 2 个注记摘掉；最近 2 个注记留着；所有实际回复一条没动",
      tip: "只演示「保留决策注记」这一个开关：建议回复、建议不回各自独立算一组，只摘更早的注记；bot 的实际回复、工具回调、user 消息都不动。示例按默认保留最近 2 个注记演示。"
    },
    trim_link_cards: {
      title: "裁切视频卡片",
      intro: "裁切前，先看窗口里的纯视频卡片（标题和链接已脱敏）。",
      rows: [
        { t: "19:01", who: "甲：", text: "这个视频太离谱了", offKept: 1, onKept: 1 },
        { t: "19:02", who: "甲：", text: "[视频卡片] 某搞笑视频（标题已脱敏）", tag: "纯视频卡片", offKept: 1, onKept: 0 },
        { t: "19:03", who: "乙：", text: "哈哈，这也太离谱了", offKept: 1, onKept: 1 },
        { t: "19:04", who: "丙：", text: "[视频卡片] 某小程序卡片（标题已脱敏）", tag: "纯视频卡片", offKept: 1, onKept: 0 },
        { t: "19:05", who: "甲：", text: "笑死", offKept: 1, onKept: 1 }
      ],
      offBadge: "关", onBadge: "开",
      offTop: "关：不去噪，视频卡片留在窗口里",
      onTop: "开：裁切前先清掉不带文字的纯视频卡片",
      offFt: "关：2 条视频卡片都留在窗口里，照样占保留条数",
      onFt: "开：2 条纯视频卡片整条清掉，条数留给真聊天",
      disabledFt: "被「丢弃视频卡片」接管：纯视频卡片在进窗口前就整条丢了，这个开关当前不生效。",
      tip: "只演示「裁切视频卡片」这一个开关：不带文字的纯视频卡片整条清掉；带文字的卡片不算。「窗口实验」里的「丢弃视频卡片」开着时由它先接管，不归这个开关管。"
    },
    trim_forward_messages: {
      title: "裁切转发消息",
      intro: "裁切前，先看窗口里的转发消息（转发里的昵称和内容已脱敏）。",
      rows: [
        { t: "17:19", who: "甲：", text: "你可以加群问", offKept: 1, onKept: 1 },
        { t: "17:21", who: "甲：", text: "[转发的聊天记录] 内存超频到 5600，打游戏老重启…", tag: "转发消息", offKept: 1, onKept: 0 },
        { t: "17:21", who: "乙：", text: "打游戏动不动重启", offKept: 1, onKept: 1 },
        { t: "17:22", who: "丙：", text: "[转发的聊天记录] 群友的配置讨论", tag: "转发消息", offKept: 1, onKept: 0 },
        { t: "17:23", who: "甲：", text: "我问到原因了", offKept: 1, onKept: 1 }
      ],
      offBadge: "关", onBadge: "开",
      offTop: "关：转发消息留在窗口里",
      onTop: "开：裁切前先清掉转发的聊天记录",
      offFt: "关：2 条转发都留在窗口里",
      onFt: "开：2 条转发消息整条清掉",
      tip: "只演示「裁切转发消息」这一个开关：转发消息整条清掉，里面的内容跟着走。"
    },
    trim_image_messages: {
      title: "裁切图片消息",
      intro: "裁切前，纯图片消息只留最近 3 组。同一个人连着发的纯图算一组。",
      rows: [
        { t: "18:48", who: "甲：", text: "[图片A]", tag: "第1组", offKept: 1, onKept: 0 },
        { t: "18:48", who: "甲：", text: "[图片B]", tag: "第1组", offKept: 1, onKept: 0 },
        { t: "18:53", who: "乙：", text: "但不是说性能测试新模型有优势吗", offKept: 1, onKept: 1 },
        { t: "18:54", who: "丙：", text: "[图片C]", tag: "第2组", offKept: 1, onKept: 1 },
        { t: "18:54", who: "乙：", text: "但是新模型要订阅罢", offKept: 1, onKept: 1 },
        { t: "18:55", who: "丁：", text: "[图片D]", tag: "第3组", offKept: 1, onKept: 1 },
        { t: "19:01", who: "甲：", text: "还算划算", offKept: 1, onKept: 1 },
        { t: "19:04", who: "丁：", text: "[图片E]", tag: "第4组", offKept: 1, onKept: 1 }
      ],
      offBadge: "关", onBadge: "开",
      offTop: "关：不去噪，纯图片都留在窗口里",
      onTop: "开：同一个人连着发的纯图只留最近 3 组",
      offFt: "关：4 组纯图全留着",
      onFt: "开：最早的 2 张（1 组）清掉，留下最近 3 组",
      tip: "只演示「裁切图片消息」这一个开关：同一个人连着发的纯图片算一组，只留最近几组；带文字的图片不算。示例按「裁切保留图片组数」默认 3 组演示。"
    },
    trim_sticker_messages: {
      title: "裁切表情图片",
      intro: "裁切前，先看窗口里的纯表情包和重复的同一张纯图。",
      rows: [
        { t: "19:11", who: "乙：", text: "好像按订阅价算，2 块多 1 亿？", offKept: 1, onKept: 1 },
        { t: "19:14", who: "甲：", text: "[表情包 · 动图]", tag: "纯表情包", offKept: 1, onKept: 0 },
        { t: "19:15", who: "丁：", text: "差不多这两天用完", offKept: 1, onKept: 1 },
        { t: "19:15", who: "乙：", text: "[图片A]", tag: "第1张 · 留下", tone: "ok", offKept: 1, onKept: 1 },
        { t: "19:15", who: "甲：", text: "[图片A]", tag: "同一张 · 重复", offKept: 1, onKept: 0 },
        { t: "19:24", who: "丁：", text: "[表情包 · 动图]", tag: "纯表情包", offKept: 1, onKept: 0 },
        { t: "19:24", who: "甲：", text: "差不多吧", offKept: 1, onKept: 1 }
      ],
      offBadge: "关", onBadge: "开",
      offTop: "关：表情包和重复的图片都留在窗口里",
      onTop: "开：纯表情包清掉；同一张纯图重复只留第一张",
      offFt: "关：所有纯表情包和重复的图片都留着",
      onFt: "开：3 条纯表情 / 重复图清掉；第一张「图片A」留着",
      tip: "只演示「裁切表情图片」这一个开关：纯表情包整条清掉；同一张纯图重复出现时只留第一张，后面的也清掉。"
    },
    trim_optimizations: {
      title: "裁切优化",
      intro: "裁切后，开头可能还挂着「未进入上下文」的行、队首残图和注记；优化会顺手整理，条数少了还会补回安全聊天。",
      rows: [
        { t: "裁后开头", who: "", text: "未进入上下文 · 甲 贴了个表情（入站通知）", tag: "跳过项", tone: "muted", offKept: 1, onKept: 0 },
        { t: "裁后开头", who: "甲：", text: "[图片] 落在队首的一张纯图", tag: "队首残图", tone: "muted", offKept: 1, onKept: 0 },
        { t: "裁后开头", who: "{bot}：", text: "决策注记 · 建议不回（只是一张图，没有文字话头）", tag: "队首注记", tone: "muted", offKept: 1, onKept: 0 },
        { t: "18:47", who: "甲：", text: "但没闲时", tag: "安全补回 · 开才回来", tone: "ok", offKept: 0, onKept: 1 },
        { t: "18:47", who: "甲：", text: "你余额少点", tag: "安全补回 · 开才回来", tone: "ok", offKept: 0, onKept: 1 },
        { t: "19:24", who: "丁：", text: "差不多这两天用完", tag: "正常保留", tone: "ok", offKept: 1, onKept: 1 }
      ],
      offBadge: "关", onBadge: "开",
      offTop: "关：裁完原样留着，开头挂着跳过项和队首残图 / 注记，也不补位",
      onTop: "开：顺手清掉开头残留；条数不够时从裁掉的尾部补回安全聊天",
      offFt: "关：跳过项和队首残图 / 注记都还在，也没有补回聊天",
      onFt: "开：开头干净了，还补回了 2 条安全聊天；正常保留的消息不动",
      tip: "只演示「裁切优化」这一个开关：管裁切后的队首清理、条数安全补位，以及开头「未进入上下文」的行。图片、表情、旧注记各自的上游去噪开关照旧。"
    }
  };
  function cndRowsHtml(def){
    return (def.rows || []).map(function(r){
      return "<div class='cnd-r' data-k0='" + (r.offKept ? "1" : "0") + "' data-k1='" + (r.onKept ? "1" : "0") + "'>" +
        "<i>" + esc(r.t || "") + "</i>" +
        (r.who ? "<b>" + cndEsc(r.who) + "</b>" : "") +
        "<span>" + cndEsc(r.text || "") + "</span>" +
        (r.tag ? "<em class='cnd-tag" + (r.tone ? " cnd-tag-" + r.tone : "") + "'>" + cndEsc(r.tag) + "</em>" : "") +
      "</div>";
    }).join("");
  }
  function cndDemoHtml(key){
    var def = CND_DEMOS[key];
    if(!def) return "";
    return (
      "<div class='dlg cnd-demo-dlg' role='dialog' aria-modal='true' aria-label='" + esc(def.title) + "示例'>" +
        "<h3>" + esc(def.title) + " · 示例</h3>" +
        "<p class='cnd-sub'>" + cndEsc(def.intro) + "</p>" +
        "<div class='cnd-stage' data-on='0'>" +
          "<div class='cnd-top'><span class='cnd-badge'>" + esc(def.offBadge || "关") + "</span><span class='cnd-top-txt'>" + cndEsc(def.offTop) + "</span></div>" +
          "<div class='cnd-rows'>" + cndRowsHtml(def) + "</div>" +
          "<div class='cnd-ft cnd-ft-off'>" + cndEsc(def.offFt) + "</div>" +
          "<div class='cnd-ft cnd-ft-on'>" + cndEsc(def.onFt) + "</div>" +
        "</div>" +
        "<p class='cnd-tip'>" + cndEsc(def.tip) + "</p>" +
        "<div class='dlg-btns'><button type='button' data-act='replay'>重播</button>" +
          "<button type='button' class='pri' data-act='ok'>知道了</button></div>" +
      "</div>");
  }
  function cndDemoOpen(key){
    var def = CND_DEMOS[key];
    if(!def) return;
    var old = document.querySelector(".cnd-demo-mask");
    if(old && old.parentNode) old.parentNode.removeChild(old);
    var mask = document.createElement("div");
    mask.className = "mask cnd-demo-mask";
    mask.innerHTML = cndDemoHtml(key);
    document.body.appendChild(mask);
    var stage = mask.querySelector(".cnd-stage");
    var badge = mask.querySelector(".cnd-badge");
    var topTxt = mask.querySelector(".cnd-top-txt");
    var timer = null, step = 0;
    function paint(){
      var on = step % 2 === 1;
      stage.setAttribute("data-on", on ? "1" : "0");
      badge.textContent = on ? cndFillBot(def.onBadge || "开") : cndFillBot(def.offBadge || "关");
      topTxt.textContent = cndFillBot(on ? def.onTop : def.offTop);
    }
    function stop(){ if(timer){ clearInterval(timer); timer = null; } }
    function start(){ stop(); step = 0; paint(); timer = setInterval(function(){ step++; paint(); }, 2600); }
    start();
    function close(){
      stop();
      document.removeEventListener("keydown", onkey, true);
      if(mask.parentNode) mask.parentNode.removeChild(mask);
    }
    function onkey(e){ if(e.key === "Escape"){ e.preventDefault(); close(); } }
    document.addEventListener("keydown", onkey, true);
    mask.addEventListener("click", function(e){
      if(e.target === mask){ close(); return; }
      var b = e.target.closest ? e.target.closest("button") : null;
      if(!b) return;
      var act = b.getAttribute("data-act");
      if(act === "replay"){ start(); return; }
      if(act === "ok"){ close(); }
    });
  }
  document.addEventListener("click", function(e){
    var b = e.target && e.target.closest ? e.target.closest("[data-cnd-demo]") : null;
    if(b){ e.preventDefault(); cndDemoOpen(b.getAttribute("data-cnd-demo")); }
  });

  function cndSwitchInfo(key){
    if(key === "protect_tool_groups") return { on: true, locked: true, disabled: false };
    var node = null;
    try{ node = document.querySelector("#settings input[data-k='" + key + "']"); }catch(err){ node = null; }
    if(node && typeof node.checked === "boolean") return { on: !!node.checked, locked: false, disabled: !!node.disabled };
    var v = configCache ? configCache[key] : undefined;
    var on;
    if(v === undefined || v === null){
      var f = schemaCache ? schemaCache[key] : null;
      on = !!(f && f.default);
    }else if(typeof v === "string"){
      on = !(v === "" || v === "0" || v === "false");
    }else{
      on = !!v;
    }
    return { on: on, locked: false, disabled: false };
  }
  function cndNumInfo(key, dflt){
    var v = null;
    try{
      var n = document.querySelector("#settings input[data-k='" + key + "']");
      if(n && n.value !== "") v = parseInt(n.value, 10);
    }catch(err){}
    if(v === null || isNaN(v)){
      if(configCache && configCache[key] != null) v = parseInt(configCache[key], 10);
      else if(schemaCache && schemaCache[key] && schemaCache[key].default != null) v = parseInt(schemaCache[key].default, 10);
    }
    return (v === null || isNaN(v)) ? dflt : v;
  }

  // 长示例素材：从最近真实群聊（gm 活跃群与当天多条快照）挑选、脱敏、轻度改写并拼成一屏；不是原始私聊记录。
  var CND_LONG_ROWS = [
    { id: "bf_1", t: "18:54", who: "甲：", text: "还算划算", kind: "backfill", rule: "trim_optimizations", backfill: true, tag: "安全补回" },
    { id: "bf_2", t: "18:54", who: "甲：", text: "跟ds一个倍率", kind: "backfill", rule: "trim_optimizations", backfill: true, tag: "安全补回" },
    { id: "tool_u", t: "12:00", who: "甲：", text: "有人@{bot}，说在现实里见过同款", kind: "user", tag: "群聊" },
    { id: "tool_c", t: "12:00", who: "{bot}：", text: "🔧 调用工具「找回引用」", kind: "tool_call", rule: "protect_tool_groups", tag: "工具调用" },
    { id: "tool_r", t: "12:00", who: "工具：", text: "找不到这条引用（编号已打码），可能已经被清理了", kind: "tool_result", rule: "protect_tool_groups", tag: "工具结果" },
    { id: "tool_reply", t: "12:01", who: "{bot}：", text: "居然真有一模一样的，在哪儿见到的？", kind: "reply", rule: "protect_tool_groups", tag: "实际回复 · 保留" },
    { id: "note_u1", t: "15:23", who: "甲：", text: "这工具更新一次就要重登一次", kind: "user", tag: "群聊" },
    { id: "note_1", t: "15:24", who: "{bot}：", text: "决策注记 · 建议回复（吐槽更新后要重登）", kind: "note", rule: "keep_assistant_enabled", note: true },
    { id: "reply_1", t: "15:24", who: "{bot}：", text: "这也太不省心了，连登录状态都存不住吗。", kind: "reply", tag: "实际回复 · 一直保留" },
    { id: "user_1526", t: "15:26", who: "乙：", text: "这工具现在用量涨得也太快了吧，开个机器人一天能消耗大几百", kind: "user", tag: "群聊" },
    { id: "note_2", t: "15:59", who: "{bot}：", text: "决策注记 · 建议不回（群里在连发图片表情，没文字话头）", kind: "note", rule: "keep_assistant_enabled", note: true },
    { id: "user_1601", t: "16:01", who: "丙：", text: "新模型看着还行", kind: "user", tag: "群聊" },
    { id: "note_3", t: "16:01", who: "{bot}：", text: "决策注记 · 建议回复（新模型讨论，话题明确可接）", kind: "note", rule: "keep_assistant_enabled", note: true },
    { id: "reply_3", t: "16:03", who: "{bot}：", text: "确实，比上一代强太多了，细节规整了不少。", kind: "reply", tag: "实际回复 · 一直保留" },
    { id: "note_4", t: "16:10", who: "{bot}：", text: "决策注记 · 建议不回（只有一张图，没有文字话头）", kind: "note", rule: "keep_assistant_enabled", note: true },
    { id: "fw_u1", t: "17:19", who: "甲：", text: "你可以加群问", kind: "user", tag: "群聊" },
    { id: "fw_1", t: "17:21", who: "甲：", text: "[转发的聊天记录] 内存超频到 5600，打游戏老重启…", kind: "forward", rule: "trim_forward_messages", tag: "转发消息" },
    { id: "fw_u2", t: "17:21", who: "乙：", text: "打游戏动不动重启", kind: "user", tag: "群聊" },
    { id: "fw_2", t: "17:22", who: "丙：", text: "[转发的聊天记录] 群友的配置讨论", kind: "forward", rule: "trim_forward_messages", tag: "转发消息" },
    { id: "skip_top", t: "18:46", who: "", text: "未进入上下文 · 甲 贴了个表情（入站通知）", kind: "skip", rule: "trim_optimizations", tag: "跳过项" },
    { id: "turn_1", t: "18:47", who: "甲：", text: "新模型国际版上了，免费", kind: "user", rule: "protect_turn_messages", turn: true, turnCut: true, tag: "同一轮 · 前 2 条" },
    { id: "turn_2", t: "18:47", who: "甲：", text: "国内 0.1 倍率，比 DS 便宜 0.01", kind: "user", rule: "protect_turn_messages", turn: true, turnCut: true, tag: "同一轮 · 前 2 条" },
    { id: "turn_3", t: "18:47", who: "甲：", text: "但没闲时", kind: "user", rule: "protect_turn_messages", turn: true, turnCut: false, tag: "同一轮 · 第 3 条" },
    { id: "img_u1", t: "18:47", who: "甲：", text: "你余额少点", kind: "user", tag: "群聊" },
    { id: "img_1", t: "18:48", who: "甲：", text: "[图片A]", kind: "image", rule: "trim_image_messages", tag: "第1组 · 最早" },
    { id: "img_2", t: "18:48", who: "甲：", text: "[图片B]", kind: "image", rule: "trim_image_messages", tag: "第1组 · 最早" },
    { id: "img_u2", t: "18:53", who: "乙：", text: "但不是说性能测试新模型有优势吗", kind: "user", tag: "群聊" },
    { id: "img_3", t: "18:54", who: "丙：", text: "[图片C]", kind: "image", tag: "第2组 · 留下" },
    { id: "img_u3", t: "18:54", who: "乙：", text: "但是新模型要订阅罢", kind: "user", tag: "群聊" },
    { id: "note_5", t: "18:54", who: "{bot}：", text: "决策注记 · 建议不回（群友在聊新模型价格，没人点名{bot}）", kind: "note", rule: "keep_assistant_enabled", note: true },
    { id: "img_4", t: "18:55", who: "丁：", text: "[图片D]", kind: "image", tag: "第3组 · 留下" },
    { id: "note_6", t: "18:58", who: "{bot}：", text: "决策注记 · 建议不回（在聊订阅价格，没有可接的话头）", kind: "note", rule: "keep_assistant_enabled", note: true },
    { id: "vid_1", t: "19:02", who: "丁：", text: "[视频卡片] 某小程序卡片（标题已脱敏）", kind: "video", rule: "trim_link_cards", tag: "纯视频卡片" },
    { id: "img_5", t: "19:04", who: "丁：", text: "[图片E]", kind: "image", tag: "第4组 · 留下" },
    { id: "stk_u1", t: "19:11", who: "乙：", text: "好像按订阅价算，2 块多 1 亿？", kind: "user", tag: "群聊" },
    { id: "note_7", t: "19:11", who: "{bot}：", text: "决策注记 · 建议不回（群友在聊模型价格，没点名{bot}）", kind: "note", rule: "keep_assistant_enabled", note: true },
    { id: "stk_1", t: "19:14", who: "甲：", text: "[表情包 · 动图]", kind: "sticker", rule: "trim_sticker_messages", tag: "纯表情包" },
    { id: "stk_u2", t: "19:15", who: "丁：", text: "差不多这两天用完", kind: "user", tag: "群聊" },
    { id: "dup_1", t: "19:15", who: "乙：", text: "[图片A]", kind: "image_keep", tag: "同一张 · 第 1 张留下" },
    { id: "dup_2", t: "19:15", who: "甲：", text: "[图片A]", kind: "dup", rule: "trim_sticker_messages", tag: "同一张 · 重复" },
    { id: "note_8", t: "19:19", who: "{bot}：", text: "决策注记 · 建议不回（只是图片，没有可接的文字话头）", kind: "note", rule: "keep_assistant_enabled", note: true },
    { id: "stk_2", t: "19:24", who: "丁：", text: "[表情包 · 动图]", kind: "sticker", rule: "trim_sticker_messages", tag: "纯表情包" },
    { id: "stk_u3", t: "19:24", who: "甲：", text: "好吧", kind: "user", tag: "群聊" },
    { id: "note_9", t: "19:25", who: "{bot}：", text: "决策注记 · 建议不回（图片刷屏，没有文字话头）", kind: "note", rule: "keep_assistant_enabled", note: true }
  ];
  var CND_LONG_PHASES = [
    { badge: "裁切前", text: "完整群聊一屏：工具、回复、转发、卡片、图片、表情、注记、跳过项都在" },
    { badge: "先保护", text: "工具组和同一人连发的这一轮先圈住：切点不拆开它们" },
    { badge: "去噪", text: "按当前开着的去噪 / 注记开关：该清的清，关着的和实际回复都留下" },
    { badge: "整理完成", text: "裁切优化收尾：开头没用的残留和跳过项收掉，条数不够从裁掉的尾部补回安全聊天" }
  ];
  function cndLongSummary(states){
    var on = [], off = [], dead = [];
    CND_KEYS.forEach(function(k){
      var info = states[k] || { on: false, locked: false, disabled: false };
      if(info.disabled && !info.locked) dead.push(CND_TITLES[k]);
      else if(info.on) on.push(CND_TITLES[k]);
      else off.push(CND_TITLES[k]);
    });
    var s = "当前开着 " + on.length + " / " + CND_KEYS.length + " 个开关";
    s += on.length ? ("：" + on.join("、")) : "（全部关闭）";
    if(off.length) s += "；关着：" + off.join("、");
    if(dead.length) s += "；" + dead.join("、") + " 被其它设置接管，当前不生效";
    return s + "。只读演示，不改设置。";
  }
  function cndLongRowHtml(r){
    return "<div class='cnd-lr' data-lid='" + esc(r.id) + "' data-kind='" + esc(r.kind || "") + "' data-state='pending'>" +
      "<i>" + esc(r.t || "") + "</i>" +
      (r.who ? "<b>" + cndEsc(r.who) + "</b>" : "") +
      "<span class='cnd-ltxt'>" + cndEsc(r.text || "") + "</span>" +
      (r.tag && !r.note ? "<em class='cnd-ltag" + (r.tone ? " cnd-tag-" + r.tone : "") + "'>" + cndEsc(r.tag) + "</em>" : "") +
      (r.note ? "<em class='cnd-ltag cnd-lnote-tag'></em>" : "") +
      "<em class='cnd-lmark'></em></div>";
  }
  function cndLongHtml(){
    var tip = "蓝框 = 保护项先圈住；绿框 = 留下；划掉 = 按当前开关收掉；「补回」= 裁切优化从刚裁掉的尾部补回来的安全聊天。名字、编号、链接和隐私都已脱敏；示例里的机器人名字会显示当前昵称。";
    return "<div class='dlg cnd-long-dlg' role='dialog' aria-modal='true' aria-label='长示例'>" +
      "<div class='cnd-long-head'><h3>长示例 · 一整段真实群聊</h3>" +
        "<button type='button' class='mini cnd-long-close' data-act='close' title='收起长示例'>收起</button></div>" +
      "<p class='cnd-long-sub'>素材取自最近的真实群聊，已脱敏并把同一天几段相关片段拼成一屏：保护项先圈住，再按当前开关把噪声、旧注记和裁切后的残留一步步收掉。</p>" +
      "<div class='cnd-long-sum'></div>" +
      "<div class='cnd-long-stage' data-phase='0'>" +
        "<div class='cnd-long-top'><span class='cnd-badge'></span><span class='cnd-long-phase-txt'></span><span class='cnd-long-count'></span></div>" +
        "<div class='cnd-long-rows'>" + CND_LONG_ROWS.map(cndLongRowHtml).join("") + "</div>" +
      "</div>" +
      "<p class='cnd-long-tip'>" + esc(tip) + "</p>" +
      "<div class='dlg-btns'><button type='button' data-act='replay'>重播</button>" +
        "<button type='button' class='pri' data-act='ok'>知道了</button></div>" +
    "</div>";
  }
  function cndLongOldNoteIds(keepGroups){
    var notes = CND_LONG_ROWS.filter(function(r){ return !!r.note; });
    var keepN = Math.max(0, parseInt(keepGroups, 10) || 0);
    var old = {};
    notes.slice(0, Math.max(0, notes.length - keepN)).forEach(function(r){ old[r.id] = true; });
    return old;
  }
  function cndLongView(stateMap, phase, keepGroups){
    var oldNoteIds = cndLongOldNoteIds(keepGroups);
    var out = { oldNoteIds: oldNoteIds, rows: {}, total: 0, gone: 0, kept: 0 };
    CND_LONG_ROWS.forEach(function(r){
      var res = "keep";
      var info = stateMap[r.rule];
      if(info){
        if(r.rule === "trim_link_cards") res = info.disabled ? "dead" : (info.on ? "gone" : "keep");
        else if(r.rule === "trim_optimizations") res = info.on ? "gone" : "keep";
        else if(r.rule === "protect_tool_groups") res = "protect";
        else if(r.rule === "protect_turn_messages") res = info.on ? "protect" : (r.turnCut ? "gone" : "keep");
        else if(r.rule === "keep_assistant_enabled") res = (!info.on || !oldNoteIds[r.id]) ? "keep" : "gone";
        else if(r.rule === "trim_forward_messages" || r.rule === "trim_image_messages" || r.rule === "trim_sticker_messages") res = info.on ? "gone" : "keep";
      }
      var state = "pending", mark = "";
      if(r.backfill){
        if(phase >= 3){
          var onOpt = !!(stateMap.trim_optimizations && stateMap.trim_optimizations.on);
          state = onOpt ? "backfill" : "gone";
          mark = onOpt ? "补回" : "没补回";
        }else state = "waiting";
        out.rows[r.id] = { state: state, mark: mark, backfill: true };
        return;
      }
      out.total++;
      if(r.rule === "protect_tool_groups"){
        if(phase >= 1){ state = "protect"; mark = "保护中"; }
      }else if(r.rule === "protect_turn_messages"){
        if(phase >= 1){
          if(res === "protect"){ state = "protect"; mark = "整轮保护"; }
          else if(res === "gone"){ state = "gone"; mark = "被拆掉"; }
          else { state = "kept"; mark = "留下"; }
        }
      }else if(r.rule === "trim_optimizations"){
        if(phase >= 3){
          if(res === "gone"){ state = "gone"; mark = "收掉"; }
          else { state = "kept"; mark = "开关关着 · 保留"; }
        }
      }else if(["trim_link_cards", "trim_forward_messages", "trim_image_messages", "trim_sticker_messages", "keep_assistant_enabled"].indexOf(r.rule) >= 0){
        if(phase >= 2){
          if(res === "gone"){ state = "gone"; mark = r.note ? "旧注记 · 摘掉" : (r.kind === "image" ? "整条清掉" : "清掉"); }
          else if(res === "dead"){ state = "gone"; mark = "被丢弃视频卡片接管"; }
          else { state = "kept"; mark = r.note ? "注记留下" : (r.kind === "video" ? "开关不生效" : "开关关着 · 保留"); }
        }
      }
      if(state === "gone") out.gone++;
      else if(state !== "pending") out.kept++;
      out.rows[r.id] = { state: state, mark: mark };
    });
    return out;
  }
  function cndLongOpen(){
    var old = document.querySelector(".cnd-long-mask");
    if(old && old.parentNode) old.parentNode.removeChild(old);
    var mask = document.createElement("div");
    mask.className = "mask cnd-long-mask";
    mask.innerHTML = cndLongHtml();
    document.body.appendChild(mask);
    var stage = mask.querySelector(".cnd-long-stage");
    var badge = mask.querySelector(".cnd-badge");
    var topTxt = mask.querySelector(".cnd-long-phase-txt");
    var countEl = mask.querySelector(".cnd-long-count");
    var sumEl = mask.querySelector(".cnd-long-sum");
    var rowsEl = mask.querySelector(".cnd-long-rows");
    var timer = null, phase = 0, states = null;
    function readStates(){
      states = {};
      CND_KEYS.forEach(function(k){ states[k] = cndSwitchInfo(k); });
    }
    function paint(){
      var ph = CND_LONG_PHASES[phase % CND_LONG_PHASES.length];
      var view = cndLongView(states, phase, cndNumInfo("keep_assistant_groups", 2));
      stage.setAttribute("data-phase", String(phase));
      badge.textContent = ph.badge;
      var turnOff = phase === 1 && states.protect_turn_messages && !states.protect_turn_messages.on;
      topTxt.textContent = turnOff ? "同轮保护关着：切点落在这一轮中间，前 2 条被拆掉" : ph.text;
      CND_LONG_ROWS.forEach(function(r){
        var el = rowsEl.querySelector("[data-lid='" + r.id + "']");
        var vr = view.rows[r.id];
        if(!el || !vr) return;
        if(r.note){
          var nt = el.querySelector(".cnd-lnote-tag");
          if(nt){
            var oldNote = !!view.oldNoteIds[r.id];
            nt.textContent = oldNote ? "旧注记" : "最近注记";
            nt.className = "cnd-ltag cnd-lnote-tag " + (oldNote ? "cnd-tag-bad" : "cnd-tag-ok");
          }
        }
        el.setAttribute("data-state", vr.state);
        var mk = el.querySelector(".cnd-lmark");
        if(mk) mk.textContent = vr.mark || "";
      });
      countEl.textContent = phase >= 3 ? ("裁后留下 " + (view.total - view.gone) + " 条 · 清掉 " + view.gone + " 条") : ("共 " + view.total + " 条消息");
      sumEl.textContent = cndLongSummary(states);
    }
    function stop(){ if(timer){ clearInterval(timer); timer = null; } }
    function start(){
      stop(); phase = 0; readStates(); paint();
      timer = setInterval(function(){
        phase++;
        if(phase > 3){ phase = 0; readStates(); }
        paint();
      }, 3400);
    }
    start();
    function close(){
      stop();
      document.removeEventListener("keydown", onkey, true);
      if(mask.parentNode) mask.parentNode.removeChild(mask);
    }
    function onkey(e){ if(e.key === "Escape"){ e.preventDefault(); close(); } }
    document.addEventListener("keydown", onkey, true);
    mask.addEventListener("click", function(e){
      if(e.target === mask){ close(); return; }
      var b = e.target.closest ? e.target.closest("button") : null;
      if(!b) return;
      var act = b.getAttribute("data-act");
      if(act === "replay"){ start(); return; }
      if(act === "ok" || act === "close"){ close(); }
    });
  }
  function cndLongBtnHtml(){
    return "<button type='button' class='mini cnd-long-btn' data-cnd-total='1' title='一整段真实群聊的长动画示例，跟着当前开关状态变'>长示例</button>";
  }
  document.addEventListener("click", function(e){
    var b = e.target && e.target.closest ? e.target.closest("[data-cnd-total]") : null;
    if(!b) return;
    e.preventDefault();
    cndLongOpen();
  });

  paintFromCache();
  loadCompatBar();
  loadSettings();
  bindDecisionPage();
  // 用户 m04756：作用范围 / 隐藏会话不挡首屏——等配置和当前页的数据先发出去再补。
  setTimeout(function(){ loadScopes(); loadHidden(); }, 0);
