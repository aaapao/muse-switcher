#!/usr/bin/env python3
"""
把 macOS 13 / Intel 兼容补丁应用到 lucaisgrowing/muse-switcher 的上游源码。
用法: python3 apply-intel-patch.py <仓库根目录>
设计目标: 幂等、失败即报错(避免静默产出错误版本)、对上游小改动尽量宽容。
"""
import sys, re, pathlib

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
errors = []

def edit(rel, fn):
    p = ROOT / rel
    if not p.exists():
        errors.append(f"文件不存在: {rel}")
        return
    s = p.read_text(encoding="utf-8")
    ns = fn(s)
    if ns != s:
        p.write_text(ns, encoding="utf-8")

# ---------- 1. build-app.sh: SWIFT_TARGET 最低系统 14.0 -> 13.0 ----------
def patch_build(s):
    return s.replace("apple-macosx14.0", "apple-macosx13.0")
edit("scripts/build-app.sh", patch_build)

# ---------- 2. Info.plist: LSMinimumSystemVersion 14.0 -> 13.0 ----------
def patch_plist(s):
    return re.sub(
        r"(<key>LSMinimumSystemVersion</key>\s*<string>)14\.0(</string>)",
        r"\g<1>13.0\g<2>", s)
edit("macos/Info.plist", patch_plist)

# ---------- 3. Models.swift: MuseStoreFile 增加 accountCookies 存档字段 ----------
def patch_models(s):
    if "var accountCookies: [String: [CookieSpec]]" in s and "struct MuseStoreFile" in s:
        # 已打补丁(确认在 MuseStoreFile 内),跳过
        return s
    marker = "  var settings: AppSettings\n\n  enum CodingKeys: String, CodingKey {"
    if marker not in s:
        errors.append("Models.swift: 未找到 MuseStoreFile 字段锚点")
        return s
    s = s.replace(marker,
        "  var settings: AppSettings\n"
        "  /// macOS 13 兼容：系统 WKWebsiteDataStore 无持久化隔离能力，按账号在此保存 Cookie 存档。\n"
        "  var accountCookies: [String: [CookieSpec]]\n\n"
        "  enum CodingKeys: String, CodingKey {", 1)
    s = s.replace("case skills, plugins, quickPrompts, siteAdapterOverrides, settings\n  }",
                  "case skills, plugins, quickPrompts, siteAdapterOverrides, settings\n    case accountCookies\n  }", 1)
    s = s.replace("siteAdapterOverrides: [SiteAdapterConfig], settings: AppSettings\n  ) {",
                  "siteAdapterOverrides: [SiteAdapterConfig], settings: AppSettings,\n    accountCookies: [String: [CookieSpec]] = [:]\n  ) {", 1)
    s = s.replace("self.siteAdapterOverrides = siteAdapterOverrides; self.settings = settings\n  }",
                  "self.siteAdapterOverrides = siteAdapterOverrides; self.settings = settings\n    self.accountCookies = accountCookies\n  }", 1)
    s = s.replace("settings = try c.decodeIfPresent(AppSettings.self, forKey: .settings) ?? defaultSettings()\n  }",
                  "settings = try c.decodeIfPresent(AppSettings.self, forKey: .settings) ?? defaultSettings()\n"
                  "    accountCookies = try c.decodeIfPresent([String: [CookieSpec]].self, forKey: .accountCookies) ?? [:]\n  }", 1)
    return s
edit("macos/Sources/Models.swift", patch_models)

# ---------- 4. ExternalTransport.swift: 兼容工厂 + ProxyConfiguration 可用性 ----------
def patch_external(s):
    if "func makeIsolatedDataStore" not in s:
        # import WebKit
        if "import WebKit" not in s:
            s = s.replace("import Network\n", "import Network\nimport WebKit\n", 1)
        # 在第一个 import 块后插入工厂函数
        insert_at = s.find("\n\n", s.find("import "))
        if insert_at < 0:
            errors.append("ExternalTransport.swift: 未找到 import 块结束位置")
            return s
        factory = (
            "\n\n/// macOS 14+ 使用按账号隔离且持久化的数据存储；macOS 13 使用独立内存存储（账号间隔离，重启后靠 accountCookies 存档恢复登录态）。\n"
            "func makeIsolatedDataStore(forIdentifier uuid: UUID) -> WKWebsiteDataStore {\n"
            "  if #available(macOS 14.0, *) {\n"
            "    return WKWebsiteDataStore(forIdentifier: uuid)\n"
            "  }\n"
            "  return WKWebsiteDataStore.nonPersistent()\n"
            "}\n\n"
            "/// macOS 13 兼容：判断当前是否使用「内存存储 + Cookie 存档」模式。\n"
            "func usesArchivedCookiesFallback() -> Bool {\n"
            "  if #available(macOS 14.0, *) { return false }\n"
            "  return true\n"
            "}"
        )
        s = s[:insert_at] + factory + s[insert_at:]
    # ProxyConfiguration 加 @available
    if "func makeProxyConfiguration" in s and "@available(macOS 14.0, *)\nfunc makeProxyConfiguration" not in s:
        s = s.replace("func makeProxyConfiguration(from proxyUrl: String) -> ProxyConfiguration? {",
                      "@available(macOS 14.0, *)\nfunc makeProxyConfiguration(from proxyUrl: String) -> ProxyConfiguration? {", 1)
    return s
edit("macos/Sources/ExternalTransport.swift", patch_external)

# ---------- 5. AppController.swift: 数据_store 工厂 + Cookie 存档 + 代理守卫 + 字典拆分 ----------
def patch_controller(s):
    # deterministicDataStoreUUID 保留(上游新增,更稳健),只把 WKWebsiteDataStore(forIdentifier:) 换成工厂
    s = s.replace("WKWebsiteDataStore(forIdentifier: uuid)", "makeIsolatedDataStore(forIdentifier: uuid)")
    s = s.replace("WKWebsiteDataStore(forIdentifier: accountId)", "makeIsolatedDataStore(forIdentifier: UUID(uuidString: accountId) ?? UUID())")

    # 代理配置块加 #available：逐行状态机。遇到 "if let proxyUrl ... makeProxyConfiguration" 起始行，
    # 若其上方已有 #available 则跳过；否则记录该块(到同级 } 结束，可能含 else)，整体缩进并包裹。
    src_lines = s.split("\n")
    out = []
    i = 0
    while i < len(src_lines):
        ln = src_lines[i]
        is_start = ("if let proxyUrl" in ln and "makeProxyConfiguration" in ln)
        if is_start:
            indent = len(ln) - len(ln.lstrip())
            # 若上面一行已经是 #available，说明幂等重跑，原样保留整块
            prev = out[-1] if out else ""
            if "#available(macOS 14.0" in prev:
                out.append(ln); i += 1; continue
            # 收集整块：从 i 开始，跟踪大括号深度，直到回到 indent 级别的闭合 }
            block = []
            depth = 0
            j = i
            while j < len(src_lines):
                bl = src_lines[j]
                block.append(bl)
                depth += bl.count("{") - bl.count("}")
                if j > i and depth == 0 and (len(bl) - len(bl.lstrip())) == indent and bl.strip() == "}":
                    break
                j += 1
            pad = " " * indent
            out.append(f"{pad}if #available(macOS 14.0, *) {{")
            for bl in block:
                out.append(("  " + bl) if bl.strip() else bl)
            out.append(f"{pad}}}")
            i = j + 1
            continue
        out.append(ln)
        i += 1
    s = "\n".join(out)
    # 校验：每个 proxyConfigurations 赋值所在 if 块外必须紧邻 #available
    plines = s.split("\n")
    for idx, ln in enumerate(plines):
        if "proxyConfigurations" in ln and "=" in ln:
            ctx = "\n".join(plines[max(0, idx-5):idx+1])
            if "#available(macOS 14.0" not in ctx:
                errors.append(f"AppController.swift: proxyConfigurations 未被 #available 包裹 @L{idx+1}")

    # 注入 Cookie 存档辅助函数(放在 writeCookies 之前)
    if "func restoreArchivedCookies" not in s and "func writeCookies" in s:
        helpers = (
            "  /// macOS 13 兼容：合并 Cookie 进账号存档。\n"
            "  private func mergeCookiesIntoArchive(_ cookies: [CookieSpec], accountId: String) {\n"
            "    guard usesArchivedCookiesFallback() else { return }\n"
            "    var merged = store.accountCookies[accountId] ?? []\n"
            "    for spec in cookies {\n"
            "      let key = \"\\(spec.domain.lowercased())|\\(spec.path)|\\(spec.name)\"\n"
            "      merged.removeAll { \"\\($0.domain.lowercased())|\\($0.path)|\\($0.name)\" == key }\n"
            "      merged.append(spec)\n"
            "    }\n"
            "    store.accountCookies[accountId] = merged\n"
            "  }\n\n"
            "  /// macOS 13 兼容：把活跃页面内存存储的 Cookie 快照写入存档并落盘。\n"
            "  private func archiveCookiesFromStore(_ accountId: String, dataStore: WKWebsiteDataStore) async {\n"
            "    guard usesArchivedCookiesFallback() else { return }\n"
            "    let all = await dataStore.httpCookieStore.allCookies()\n"
            "    let specs = all.filter { isMuseAllowedCookieDomain($0.domain) }.map(cookieSpec(from:))\n"
            "    store.accountCookies[accountId] = specs\n"
            "    StorePersistence.saveAtomic(store, to: storeUrl)\n"
            "  }\n\n"
            "  /// macOS 13 兼容：页面加载前把存档 Cookie 注入内存存储。\n"
            "  private func restoreArchivedCookies(_ accountId: String, into dataStore: WKWebsiteDataStore) async {\n"
            "    guard usesArchivedCookiesFallback() else { return }\n"
            "    guard let specs = store.accountCookies[accountId], !specs.isEmpty else { return }\n"
            "    for spec in specs {\n"
            "      if let hc = makeHTTPCookie(from: spec) { await dataStore.httpCookieStore.setCookie(hc) }\n"
            "    }\n"
            "  }\n\n"
        )
        s = s.replace("  private func writeCookies(", helpers + "  private func writeCookies(", 1)

    # readCookies: warm 账号同步到存档 + 冷账号走存档
    if "if usesArchivedCookiesFallback() { return store.accountCookies" in s:
        pass  # 已打补丁(幂等)
    elif "if usesArchivedCookiesFallback() {\n      return store.accountCookies" not in s:
        old = (
            "  private func readCookies(fromAccountId accountId: String) async -> [CookieSpec] {\n"
            "    let uuid = deterministicDataStoreUUID(for: accountId)\n"
            "    let dataStore = warmPool[accountId]?.dataStore ?? makeIsolatedDataStore(forIdentifier: uuid)\n"
            "    let all = await dataStore.httpCookieStore.allCookies()\n"
            "    return all.filter { isMuseAllowedCookieDomain($0.domain) }.map(cookieSpec(from:))\n"
            "  }")
        new = (
            "  private func readCookies(fromAccountId accountId: String) async -> [CookieSpec] {\n"
            "    let uuid = deterministicDataStoreUUID(for: accountId)\n"
            "    if let entry = warmPool[accountId] {\n"
            "      let all = await entry.dataStore.httpCookieStore.allCookies()\n"
            "      let specs = all.filter { isMuseAllowedCookieDomain($0.domain) }.map(cookieSpec(from:))\n"
            "      if usesArchivedCookiesFallback() { store.accountCookies[accountId] = specs }\n"
            "      return specs\n"
            "    }\n"
            "    if usesArchivedCookiesFallback() { return store.accountCookies[accountId] ?? [] }\n"
            "    let dataStore = makeIsolatedDataStore(forIdentifier: uuid)\n"
            "    let all = await dataStore.httpCookieStore.allCookies()\n"
            "    return all.filter { isMuseAllowedCookieDomain($0.domain) }.map(cookieSpec(from:))\n"
            "  }")
        if old in s:
            s = s.replace(old, new, 1)
        else:
            errors.append("AppController.swift: readCookies 结构未匹配(需人工检查)")

    # writeCookies: 写入存档
    if "mergeCookiesIntoArchive(cookies, accountId: accountId)" not in s:
        # 在 writeCookies 的 setCookie 循环后、return count 前插入
        marker = "    return count\n  }\n\n  private func readCookies"
        s = s.replace(marker,
            "    mergeCookiesIntoArchive(cookies, accountId: accountId)\n"
            "    return count\n  }\n\n  private func readCookies", 1)

    # ensureAccountView: 新建页面前注入存档 Cookie (在 webView.load 之前)
    if "restoreArchivedCookies(accountId, into: entry.dataStore)" not in s:
        s = s.replace(
            '    entry.webView.load(URLRequest(url: URL(string: "https://muse.ai/")!))\n    layoutWebViews()',
            '    await restoreArchivedCookies(accountId, into: entry.dataStore)\n'
            '    entry.webView.load(URLRequest(url: URL(string: "https://muse.ai/")!))\n    layoutWebViews()', 1)

    # clearBeforeImport: 清空时同步清存档
    if "if usesArchivedCookiesFallback() { store.accountCookies[accountId] = [] }" not in s:
        s = s.replace(
            '      await entry.dataStore.removeData(ofTypes: WKWebsiteDataStore.allWebsiteDataTypes(), modifiedSince: .distantPast)\n    }\n    if let cookies = initialCookies',
            '      await entry.dataStore.removeData(ofTypes: WKWebsiteDataStore.allWebsiteDataTypes(), modifiedSince: .distantPast)\n'
            '      if usesArchivedCookiesFallback() { store.accountCookies[accountId] = [] }\n    }\n    if let cookies = initialCookies', 1)

    # removeWarmEntry: 页面回收前异步存档
    if "await self.archiveCookiesFromStore" not in s:
        s = s.replace(
            "  private func removeWarmEntry(_ accountId: String) {\n"
            "    if let entry = warmPool.removeValue(forKey: accountId) {\n",
            "  private func removeWarmEntry(_ accountId: String) {\n"
            "    if let entry = warmPool.removeValue(forKey: accountId) {\n"
            "      if usesArchivedCookiesFallback() {\n"
            "        let dataStore = entry.dataStore\n"
            "        Task { @MainActor [weak self] in\n"
            "          guard let self else { return }\n"
            "          await self.archiveCookiesFromStore(accountId, dataStore: dataStore)\n"
            "        }\n"
            "      }\n", 1)

    # refreshAllCookieExpiries: 周期同步时落盘存档
    if "if usesArchivedCookiesFallback() {\n      StorePersistence.saveAtomic(store, to: storeUrl)" not in s:
        s = s.replace(
            "    if changed { persistAndEmit() }\n  }\n\n  func probeAccountView",
            "    if usesArchivedCookiesFallback() {\n"
            "      StorePersistence.saveAtomic(store, to: storeUrl)\n"
            "    }\n"
            "    if changed { persistAndEmit() }\n  }\n\n  func probeAccountView", 1)

    # clearAccountSession: 退出登录清存档 (锚点: removeData 后的 authState)
    s = s.replace(
        "      await ds.removeData(ofTypes: WKWebsiteDataStore.allWebsiteDataTypes(), modifiedSince: .distantPast)\n"
        "      store.accounts[idx].authState = \"logged_out\"",
        "      await ds.removeData(ofTypes: WKWebsiteDataStore.allWebsiteDataTypes(), modifiedSince: .distantPast)\n"
        "      if usesArchivedCookiesFallback() { store.accountCookies.removeValue(forKey: id) }\n"
        "      store.accounts[idx].authState = \"logged_out\"", 1)

    # deleteAccount: 删除账号清存档
    s = s.replace(
        "      let removed = store.accounts.remove(at: idx)\n"
        "      if let entry = warmPool.removeValue(forKey: id)",
        "      let removed = store.accounts.remove(at: idx)\n"
        "      if usesArchivedCookiesFallback() { store.accountCookies.removeValue(forKey: id) }\n"
        "      if let entry = warmPool.removeValue(forKey: id)", 1)

    # remove(forIdentifier:) 是 14+ API，需 #available 包裹。用正则匹配任意形态，避免锚点随上游改动失效。
    rm_lines = s.split("\n")
    rm_out = []
    for rl in rm_lines:
        if "WKWebsiteDataStore.remove(forIdentifier:" in rl and "#available" not in rl:
            indent = len(rl) - len(rl.lstrip())
            pad = " " * indent
            # 检查上一行是否已是 #available(幂等)
            if rm_out and "#available(macOS 14.0" in rm_out[-1]:
                rm_out.append(rl)
                continue
            rm_out.append(f"{pad}if #available(macOS 14.0, *) {{")
            rm_out.append("  " + rl)
            rm_out.append(f"{pad}}}")
        else:
            rm_out.append(rl)
    s = "\n".join(rm_out)

    # 超大字典字面量拆分：把 "return (true, [\n...\n<indent>], nil)" 拆成显式类型局部变量，避免编译器 typecheck 超时
    tlines = s.split("\n")
    tout = []
    ti = 0
    while ti < len(tlines):
        tl = tlines[ti]
        if tl.strip() == "return (true, [":
            indent = len(tl) - len(tl.lstrip())
            # 找同级 "], nil)" 结束
            tj = ti + 1
            while tj < len(tlines) and not (tlines[tj].strip() == "], nil)" and (len(tlines[tj]) - len(tlines[tj].lstrip())) == indent):
                tj += 1
            if tj < len(tlines):
                pad = " " * indent
                tout.append(f"{pad}let result: [String: Any] = [")
                for bl in tlines[ti+1:tj]:
                    tout.append(bl)
                tout.append(f"{pad}]")
                tout.append(f"{pad}return (true, result, nil)")
                ti = tj + 1
                continue
        tout.append(tl)
        ti += 1
    s = "\n".join(tout)

    # MobileMirrorView: init 内 load 改为 startLoading(),创建后注入存档 Cookie
    if "func startLoading()" not in s:
        s = s.replace(
            '    self.webView.load(URLRequest(url: URL(string: "https://muse.ai/")!))\n  }\n\n  func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {\n    ready = true',
            '  }\n\n'
            '  /// macOS 13 兼容：由控制器在注入存档 Cookie 后触发加载。\n'
            '  func startLoading() {\n'
            '    guard !ready else { return }\n'
            '    webView.load(URLRequest(url: URL(string: "https://muse.ai/")!))\n'
            '  }\n\n'
            '  func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {\n    ready = true', 1)
        s = s.replace(
            "      entry = MobileMirrorView(accountId: accId, account: acc, frame: NSRect(x: 0, y: 0, width: mirrorW, height: mirrorH))\n"
            "      mobileMirrorPool[accId] = entry\n"
            "      mobileMirrorContainer?.addSubview(entry.webView)\n",
            "      entry = MobileMirrorView(accountId: accId, account: acc, frame: NSRect(x: 0, y: 0, width: mirrorW, height: mirrorH))\n"
            "      mobileMirrorPool[accId] = entry\n"
            "      mobileMirrorContainer?.addSubview(entry.webView)\n"
            "      await restoreArchivedCookies(accId, into: entry.webView.configuration.websiteDataStore)\n"
            "      entry.startLoading()\n", 1)

    return s
edit("macos/Sources/AppController.swift", patch_controller)

# ---------- 汇总 ----------
if errors:
    print("补丁应用失败，需人工介入：")
    for e in errors:
        print("  -", e)
    sys.exit(1)
print("补丁应用成功（macOS 13 / Intel 兼容）。")
