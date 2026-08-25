/**
 * CatJudge Node.js Sidecar — Playwright JS Script Executor
 *
 * 持久化 Node.js 进程，通过 HTTP JSON-RPC 与 Python FastAPI 服务器通信。
 * 通过 CDP 连接到 Python 管理的 Chromium 实例，使用 vm 模块在沙箱中执行
 * LLM 生成的 Playwright JavaScript 脚本。
 *
 * 启动参数: node sidecar.js <playwright_driver_path>
 *
 * 通信协议: HTTP POST /rpc (JSON body)
 *   → POST /rpc  {"id":"uuid","method":"connect","params":{"session_id":"s1","cdp_url":"http://127.0.0.1:9100"}}
 *   ← 200 OK     {"id":"uuid","success":true}
 *
 *   → POST /rpc  {"id":"uuid","method":"execute","params":{"session_id":"s1","script":"...","timeout":30000}}
 *   ← 200 OK     {"id":"uuid","success":true,"result":{...},"execution_time":0.123}
 *
 *   → POST /rpc  {"id":"uuid","method":"disconnect","params":{"session_id":"s1"}}
 *   ← 200 OK     {"id":"uuid","success":true}
 *
 *   → POST /rpc  {"id":"uuid","method":"ping","params":{}}
 *   ← 200 OK     {"id":"uuid","success":true,"sessions":["s1","s2"]}
 *
 * 启动后通过 stderr 输出 "SIDECAR_READY <port>" 信号。
 * stdin 保持打开用于优雅关闭：Python 关闭 stdin 时触发 sidecar 退出。
 */

'use strict';

const http = require('http');
const vm = require('vm');

// Playwright driver path passed as CLI argument
const PLAYWRIGHT_DRIVER_PATH = process.argv[2];
if (!PLAYWRIGHT_DRIVER_PATH) {
    process.stderr.write('ERROR: playwright driver path required as first argument\n');
    process.exit(1);
}

let chromium;
try {
    const pw = require(PLAYWRIGHT_DRIVER_PATH);
    chromium = pw.chromium;
} catch (err) {
    process.stderr.write(`ERROR: Failed to load playwright from ${PLAYWRIGHT_DRIVER_PATH}: ${err.message}\n`);
    process.exit(1);
}

// Session storage: session_id → { browser, context, page, cdpSession }
const sessions = new Map();

// ============================================================================
// Request handlers
// ============================================================================

/**
 * Connect to an existing Chromium instance via CDP.
 */
async function handleConnect(params) {
    const { session_id, cdp_url } = params;

    if (sessions.has(session_id)) {
        // Already connected — disconnect first, then reconnect
        await handleDisconnect({ session_id });
    }

    const browser = await chromium.connectOverCDP(cdp_url);
    const contexts = browser.contexts();
    if (!contexts.length) {
        await browser.close();
        throw new Error(`No browser contexts found at ${cdp_url}`);
    }

    const context = contexts[0];
    const pages = context.pages();
    if (!pages.length) {
        await browser.close();
        throw new Error(`No pages found in browser context at ${cdp_url}`);
    }

    const page = pages[0];

    let cdpSession = null;
    try {
        cdpSession = await context.newCDPSession(page);
    } catch (err) {
        // CDP session creation may fail — non-fatal, scripts can still run without it
        process.stderr.write(`WARN: CDP session creation failed for ${session_id}: ${err.message}\n`);
    }

    sessions.set(session_id, { browser, context, page, cdpSession });
    return { success: true, message: `Connected to ${cdp_url}` };
}

/**
 * Execute a Playwright JS script in a sandboxed vm context.
 */
async function handleExecute(params) {
    const { session_id, script, timeout = 30000 } = params;

    const sess = sessions.get(session_id);
    if (!sess) {
        throw new Error(`Session ${session_id} not connected. Call connect first.`);
    }

    const { page, context, cdpSession } = sess;

    // Check page is still alive
    if (page.isClosed()) {
        throw new Error(`Page is closed for session ${session_id}`);
    }

    const startTime = Date.now();
    const result_data = {};

    // Build sandbox with Playwright objects and standard JS globals
    const sandbox = vm.createContext({
        // Playwright objects
        page,
        context,
        cdpSession,
        result_data,

        // Standard globals needed for scripts
        console: {
            log: (...args) => process.stderr.write(`[JS:${session_id}] ${args.join(' ')}\n`),
            warn: (...args) => process.stderr.write(`[JS:${session_id}] WARN: ${args.join(' ')}\n`),
            error: (...args) => process.stderr.write(`[JS:${session_id}] ERROR: ${args.join(' ')}\n`),
        },
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        Promise,
        JSON,
        Math,
        Date,
        Array,
        Object,
        String,
        Number,
        Boolean,
        Buffer,
        Map,
        Set,
        WeakMap,
        WeakSet,
        RegExp,
        Error,
        TypeError,
        RangeError,
        SyntaxError,
        URL,
        URLSearchParams,
        parseInt,
        parseFloat,
        isNaN,
        isFinite,
        encodeURIComponent,
        decodeURIComponent,
        encodeURI,
        decodeURI,
        atob: typeof atob !== 'undefined' ? atob : (s) => Buffer.from(s, 'base64').toString('binary'),
        btoa: typeof btoa !== 'undefined' ? btoa : (s) => Buffer.from(s, 'binary').toString('base64'),
    });

    // Wrap script in async IIFE
    const wrapped = `(async () => {\n${script}\n})()`;

    // Execute: vm.runInContext returns the Promise from the async IIFE.
    // vm timeout only works for synchronous code, so we also wrap with Promise.race
    // for async timeout.
    let scriptResult;
    try {
        const promise = vm.runInContext(wrapped, sandbox, {
            filename: '<playwright_js_script>',
            timeout: timeout + 1000,  // sync-phase timeout (generous, async takes over)
        });

        // Async timeout via Promise.race
        const timeoutPromise = new Promise((_, reject) => {
            const timer = setTimeout(
                () => reject(new Error(`Script execution timed out after ${timeout}ms`)),
                timeout
            );
            // Don't let this timer keep Node alive
            if (timer.unref) timer.unref();
        });

        scriptResult = await Promise.race([promise, timeoutPromise]);
    } catch (err) {
        // Re-throw with cleaned-up message
        throw err;
    }

    // Collect results (same logic as Python side)
    if (scriptResult != null) {
        if (typeof scriptResult === 'object' && !Array.isArray(scriptResult)) {
            Object.assign(result_data, scriptResult);
        } else {
            result_data.return_value = scriptResult;
        }
    }

    const executionTime = (Date.now() - startTime) / 1000;

    let message;
    if (Object.keys(result_data).length > 0) {
        message = 'Playwright JS script executed successfully';
    } else {
        message = (
            'Playwright JS script executed successfully, but result_data is empty. '
            + 'To return data, use result_data.key = value or return an object.'
        );
    }

    return {
        success: true,
        message,
        result: Object.keys(result_data).length > 0 ? result_data : null,
        execution_time: executionTime,
    };
}

/**
 * Disconnect from a browser session.
 */
async function handleDisconnect(params) {
    const { session_id } = params;
    const sess = sessions.get(session_id);
    if (!sess) {
        return { success: true, message: `Session ${session_id} not connected (no-op)` };
    }

    try {
        if (sess.cdpSession) {
            await sess.cdpSession.detach().catch(() => {});
        }
        await sess.browser.close().catch(() => {});
    } catch (err) {
        process.stderr.write(`WARN: Error closing session ${session_id}: ${err.message}\n`);
    }

    sessions.delete(session_id);
    return { success: true, message: `Disconnected session ${session_id}` };
}

/**
 * Health check — returns list of connected session IDs.
 */
function handlePing() {
    return {
        success: true,
        sessions: Array.from(sessions.keys()),
        uptime: process.uptime(),
    };
}

// ============================================================================
// JSON-RPC dispatch
// ============================================================================

async function dispatch(req) {
    const { method, params = {} } = req;

    switch (method) {
        case 'connect':
            return await handleConnect(params);
        case 'execute':
            return await handleExecute(params);
        case 'disconnect':
            return await handleDisconnect(params);
        case 'ping':
            return handlePing();
        default:
            throw new Error(`Unknown method: ${method}`);
    }
}

// ============================================================================
// HTTP server transport
// ============================================================================

// 请求体大小上限（防止滥用，正常脚本不应超过此值）
const MAX_REQUEST_BYTES = 10 * 1024 * 1024;  // 10MB

const server = http.createServer(async (req, res) => {
    // 只接受 POST /rpc
    if (req.method !== 'POST' || req.url !== '/rpc') {
        res.writeHead(404, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ success: false, error: 'Not Found. Use POST /rpc' }));
        return;
    }

    // 读取请求体
    let body = '';
    let tooLarge = false;

    for await (const chunk of req) {
        body += chunk;
        if (body.length > MAX_REQUEST_BYTES) {
            tooLarge = true;
            break;
        }
    }

    if (tooLarge) {
        res.writeHead(413, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ success: false, error: `Request body exceeds ${MAX_REQUEST_BYTES} bytes` }));
        return;
    }

    // 解析 JSON
    let rpcReq;
    try {
        rpcReq = JSON.parse(body);
    } catch (err) {
        res.writeHead(400, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ id: null, success: false, error: `Invalid JSON: ${err.message}` }));
        return;
    }

    // 分发请求并返回结果
    try {
        const result = await dispatch(rpcReq);
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ id: rpcReq.id, ...result }));
    } catch (err) {
        // 应用层错误仍返回 HTTP 200（保持与调用方的错误处理语义一致）
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({
            id: rpcReq.id,
            success: false,
            error: err.message,
            error_name: err.name,
            error_stack: err.stack,
        }));
    }
});

// 监听 127.0.0.1:0 — OS 自动分配空闲端口
server.listen(0, '127.0.0.1', () => {
    const port = server.address().port;
    process.stderr.write(`SIDECAR_READY ${port}\n`);
});

// ============================================================================
// Graceful shutdown via stdin close
// ============================================================================

// stdin 保持打开用于接收关闭信号。
// 当 Python 端 close stdin 时触发 'end' 事件，开始优雅关闭。
process.stdin.resume();
process.stdin.on('end', () => {
    process.stderr.write('Sidecar stdin closed, shutting down\n');
    server.close();
    // Cleanup all sessions
    for (const [sid, sess] of sessions) {
        try {
            sess.browser.close().catch(() => {});
        } catch (_) {}
    }
    sessions.clear();
    process.exit(0);
});

// Handle uncaught errors gracefully
process.on('uncaughtException', (err) => {
    process.stderr.write(`Sidecar uncaught exception: ${err.stack}\n`);
    // Don't exit — try to keep serving
});

process.on('unhandledRejection', (reason) => {
    process.stderr.write(`Sidecar unhandled rejection: ${reason}\n`);
});
