"""应用入口：路由、模板渲染、错误处理。"""
from __future__ import annotations

import logging
import math
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import auth, charts, chunks, config, db, pools, security
from .auth import CurrentUser
from .uploads import (
    MultipartError,
    UploadTooLarge,
    commit_upload,
    discard_upload,
    parse_upload,
    sanitize_filename,
)

logger = logging.getLogger("image_web")

templates = Jinja2Templates(directory=str(config.TEMPLATES_DIR))


# --------------------------------------------------------------------------
# Jinja 辅助
# --------------------------------------------------------------------------
def human_size(value: int | None) -> str:
    if value is None:
        return "—"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if size < 1024 or unit == "PB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} PB"


def format_dt(value) -> str:
    parsed = config.to_local(value)
    return parsed.strftime("%Y-%m-%d %H:%M") if parsed else "—"


def format_date(value) -> str:
    parsed = config.to_local(value)
    return parsed.strftime("%Y-%m-%d") if parsed else "—"


templates.env.filters["human_size"] = human_size
templates.env.filters["dt"] = format_dt
templates.env.filters["date"] = format_date
templates.env.globals["config"] = config


def nav_section(path: str) -> str:
    """把请求路径映射到主导航板块，供模板高亮使用。"""
    if path == "/overview":
        return "overview"
    if path.startswith("/images/upload"):
        return "upload"
    if path == "/images" or path.startswith("/images/"):
        return "images"
    if path.startswith("/admin"):
        return "admin"
    if path.startswith("/account"):
        return "account"
    return ""


def render(request: Request, template: str, *, status_code: int = 200, **context: Any) -> HTMLResponse:
    context.setdefault("user", auth.current_user(request))
    context.setdefault("csrf_token", security.csrf_token(request))
    context.setdefault("flashes", security.pop_flashes(request))
    context.setdefault("current_path", request.url.path)
    context.setdefault("nav_section", nav_section(request.url.path))
    context.setdefault("app_name", config.APP_NAME)
    context.setdefault("app_subtitle", config.APP_SUBTITLE)
    context.setdefault("allow_registration", config.ALLOW_REGISTRATION)
    context.setdefault("max_upload_bytes", config.MAX_UPLOAD_BYTES)
    context.setdefault("chunk_size", config.CHUNK_SIZE)
    context.setdefault("display_tz_name", config.DISPLAY_TZ_NAME)
    context.setdefault("per_page", config.PER_PAGE)
    context.setdefault("show_nav", True)
    return templates.TemplateResponse(request, template, context, status_code=status_code)


def paginate(total: int, page: int, per_page: int) -> dict[str, Any]:
    pages = max(1, math.ceil(total / per_page)) if total else 1
    page = min(max(1, page), pages)
    return {
        "page": page,
        "pages": pages,
        "total": total,
        "offset": (page - 1) * per_page,
        "has_prev": page > 1,
        "has_next": page < pages,
    }


def like_pattern(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# --------------------------------------------------------------------------
# 应用生命周期
# --------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    config.ensure_dirs()
    db.open_pool()
    db.init_db()
    pools.ensure_all_dirs()
    _cleanup_stale_sessions()
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM users WHERE role = 'admin'")
            existing = cur.fetchone()["c"]
            if existing == 0:
                cur.execute(
                    """INSERT INTO users (email, name, department, password_hash, role,
                                          is_active, must_change_password, created_at)
                       VALUES (%s, %s, %s, %s, 'admin', TRUE, TRUE, now())""",
                    (
                        config.DEFAULT_ADMIN_EMAIL,
                        config.DEFAULT_ADMIN_NAME,
                        config.DEFAULT_ADMIN_DEPARTMENT,
                        security.hash_password(config.DEFAULT_ADMIN_PASSWORD),
                    ),
                )
                logger.warning(
                    "已创建初始管理员 %s（默认密码来自 IMAGE_WEB_ADMIN_PASSWORD，首次登录必须修改）",
                    config.DEFAULT_ADMIN_EMAIL,
                )
    logger.info("服务已就绪：http://%s:%s", config.HOST, config.PORT)
    try:
        yield
    finally:
        db.close_pool()


def _cleanup_stale_sessions() -> None:
    """删除超时未完成的分块上传会话与其分片。"""
    try:
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """DELETE FROM upload_sessions
                       WHERE status = 'uploading'
                         AND updated_at < now() - (%s || ' hours')::interval
                       RETURNING id""",
                    (config.UPLOAD_SESSION_TTL_HOURS,),
                )
                stale = [row["id"] for row in cur.fetchall()]
        for session_id in stale:
            chunks.cleanup_session(session_id)
        if stale:
            logger.info("清理了 %s 个超时的分块上传会话", len(stale))
    except Exception:  # pragma: no cover - 清理失败不应阻塞启动
        logger.exception("清理超时上传会话失败")


def create_app() -> FastAPI:
    app = FastAPI(title=config.APP_NAME, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def password_change_gate(request: Request, call_next):
        path = request.url.path
        if path.startswith("/static") or path in {"/healthz", "/login", "/register", "/logout"}:
            return await call_next(request)
        if path.startswith("/api/uploads/"):
            # 分块接口由各处理函数自行校验会话与 CSRF
            return await call_next(request)
        user = auth.current_user(request)
        if user is not None and user.must_change_password and path not in {"/account", "/account/password"}:
            return RedirectResponse("/account?force=1", status_code=status.HTTP_303_SEE_OTHER)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "same-origin")
        headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'self'",
        )
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=config.load_secret(),
        session_cookie="image_web_session",
        max_age=config.SESSION_MAX_AGE,
        same_site="lax",
        https_only=config.COOKIE_SECURE,
    )

    app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")

    # ------------------------------------------------------------------
    # 登录 / 注册 / 退出
    # ------------------------------------------------------------------
    @app.get("/", include_in_schema=False)
    async def root(request: Request):
        return RedirectResponse("/overview" if auth.current_user(request) else "/login", status_code=303)

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        if auth.current_user(request):
            return RedirectResponse("/overview", status_code=303)
        return render(request, "login.html", show_nav=False, email="")

    @app.post("/login")
    async def login_submit(request: Request):
        form = await security.form_with_csrf(request)
        email = security.normalize_email(form.get("email"))
        password = str(form.get("password") or "")

        key = f"{email}|{request.client.host if request.client else ''}"
        if _too_many_failures(key):
            security.flash(request, "error", "尝试次数过多，请 15 分钟后再试")
            return render(request, "login.html", show_nav=False, email=email, status_code=429)

        row = auth.get_user_by_email(email) if email else None
        if row is None or not security.verify_password(password, row["password_hash"]):
            _record_failure(key)
            security.flash(request, "error", "邮箱或密码错误")
            return render(request, "login.html", show_nav=False, email=email, status_code=401)

        if not row["is_active"]:
            security.flash(request, "error", "账号已停用，请联系管理员")
            return render(request, "login.html", show_nav=False, email=email, status_code=403)

        _clear_failures(key)
        auth.login_session(request, row["id"])
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE users SET last_login_at = now() WHERE id = %s", (row["id"],))
        security.flash(request, "success", f"欢迎回来，{row['name']}")
        return RedirectResponse("/account?force=1" if row["must_change_password"] else "/overview", status_code=303)

    @app.get("/register", response_class=HTMLResponse)
    async def register_form(request: Request):
        if not config.ALLOW_REGISTRATION:
            raise HTTPException(status_code=404, detail="注册功能未开放")
        if auth.current_user(request):
            return RedirectResponse("/overview", status_code=303)
        return render(request, "register.html", show_nav=False, form={})

    @app.post("/register")
    async def register_submit(request: Request):
        if not config.ALLOW_REGISTRATION:
            raise HTTPException(status_code=404, detail="注册功能未开放")
        form = await security.form_with_csrf(request)
        data = {
            "email": security.normalize_email(form.get("email")),
            "name": security.clean_text(form.get("name"), 60),
            "department": security.clean_text(form.get("department"), 80),
        }
        password = str(form.get("password") or "")
        confirm = str(form.get("password_confirm") or "")
        error = _validate_registration(data, password, confirm)
        user_id: int | None = None
        if error is None:
            with db.get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM users WHERE lower(email) = lower(%s)", (data["email"],))
                    if cur.fetchone():
                        error = "该邮箱已注册"
                    else:
                        cur.execute(
                            """INSERT INTO users (email, name, department, password_hash, role,
                                                  is_active, must_change_password, created_at)
                               VALUES (%s, %s, %s, %s, 'user', TRUE, FALSE, now())
                               RETURNING id""",
                            (
                                data["email"],
                                data["name"],
                                data["department"],
                                security.hash_password(password),
                            ),
                        )
                        user_id = int(cur.fetchone()["id"])
        if error is None and user_id is not None:
            auth.login_session(request, user_id)
            security.flash(request, "success", "注册成功，欢迎使用")
            return RedirectResponse("/overview", status_code=303)
        return render(request, "register.html", show_nav=False, form=data, status_code=400)

    @app.post("/logout")
    async def logout(request: Request):
        await security.form_with_csrf(request)
        auth.logout_session(request)
        return RedirectResponse("/login", status_code=303)

    # ------------------------------------------------------------------
    # 镜像库
    # ------------------------------------------------------------------
    @app.get("/images", response_class=HTMLResponse)
    async def list_images(request: Request, user: CurrentUser = Depends(auth.require_user)):
        q = security.clean_text(request.query_params.get("q"), 100)
        scope = request.query_params.get("scope", "all")
        if scope not in {"all", "mine"}:
            scope = "all"
        if not user.is_admin:
            scope = "mine"
        page = _int_param(request.query_params.get("page"), 1)
        systems = _multi_param(request.query_params, "system", 60)
        archs = _multi_param(request.query_params, "arch", 40)
        departments = _multi_param(request.query_params, "department", 60)
        pools_sel = _multi_param(request.query_params, "pool", 12, digits=True)
        sort = request.query_params.get("sort", "new")
        if sort not in {"new", "old", "size", "downloads", "name"}:
            sort = "new"

        total, rows = _query_images(
            search=q,
            page=page,
            owner_id=None if user.is_admin and scope == "all" else user.id,
            os_names=systems,
            archs=archs,
            departments=departments,
            pool_ids=[int(v) for v in pools_sel],
            sort=sort,
        )
        pagination = paginate(total, page, config.PER_PAGE)
        stats = _stats_for_user(user.id)
        selected = {
            "system": systems,
            "arch": archs,
            "department": departments,
            "pool": pools_sel,
        }
        filters = {
            "q": q,
            "scope": scope,
            "sort": sort,
            **selected,
        }
        base_pairs: list[tuple[str, str]] = []
        if q:
            base_pairs.append(("q", q))
        if scope == "mine":
            base_pairs.append(("scope", "mine"))
        for key, values in selected.items():
            base_pairs.extend((key, value) for value in values)
        if sort != "new":
            base_pairs.append(("sort", sort))
        active_count = sum(len(v) for v in selected.values())
        return render(
            request,
            "images.html",
            images=rows,
            q=q,
            scope=scope,
            filters=filters,
            selected=selected,
            active_filter_count=active_count,
            options=_filter_options(None if user.is_admin and scope == "all" else user.id),
            pagination=pagination,
            base_qs=urlencode(base_pairs),
            stats=stats,
        )

    @app.get("/images/upload", response_class=HTMLResponse)
    async def upload_form(request: Request, user: CurrentUser = Depends(auth.require_user)):
        available = pools.list_pools(active_only=True)
        default = pools.default_pool()
        default_id = default.id if default else None
        free = pools.disk_free(fallback=config.UPLOAD_DIR)
        return render(
            request,
            "upload.html",
            free_bytes=free,
            form={},
            errors=[],
            pools=available,
            default_pool_id=default_id,
        )

    @app.post("/images/upload")
    async def upload_submit(request: Request, user: CurrentUser = Depends(auth.require_user)):
        """无 JS 回退：整包 multipart 上传。"""
        wants_json = "application/json" in request.headers.get("accept", "").lower()

        def fail(message: str, code: int = 400):
            if wants_json:
                return JSONResponse({"ok": False, "error": message}, status_code=code)
            security.flash(request, "error", message)
            return RedirectResponse("/images/upload", status_code=303)

        content_length = request.headers.get("content-length", "")
        overhead = 4 * 1024 * 1024
        if content_length.isdigit() and int(content_length) > config.MAX_UPLOAD_BYTES + overhead:
            return fail(f"文件超过大小限制（{human_size(config.MAX_UPLOAD_BYTES)}）", 413)

        if pools.disk_free(fallback=config.UPLOAD_DIR) < config.MIN_FREE_BYTES:
            return fail("服务器存储空间不足，请联系管理员", 507)

        try:
            parsed = await parse_upload(
                request.stream(),
                request.headers.get("content-type", ""),
                config.UPLOAD_DIR,
                config.MAX_UPLOAD_BYTES,
            )
        except UploadTooLarge:
            return fail(f"文件超过大小限制（{human_size(config.MAX_UPLOAD_BYTES)}）", 413)
        except MultipartError as exc:
            return fail(str(exc), 400)

        try:
            security.verify_csrf(request, parsed.fields.get("csrf_token"))
        except HTTPException:
            discard_upload(parsed, config.UPLOAD_DIR)
            raise

        try:
            pool_id = int(parsed.fields.get("pool_id") or 0) or None
        except (TypeError, ValueError):
            pool_id = None
        try:
            pool = pools.pick_upload_pool(pool_id)
        except pools.PoolError as exc:
            discard_upload(parsed, config.UPLOAD_DIR)
            return fail(str(exc), 400)
        target_dir = pools.ensure_pool_dir(pool)

        meta = {
            "os_name": security.clean_text(parsed.fields.get("os_name"), 80),
            "os_version": security.clean_text(parsed.fields.get("os_version"), 80),
            "architecture": security.clean_text(parsed.fields.get("architecture"), 40),
            "description": security.clean_text(parsed.fields.get("description"), 1000),
        }

        commit_upload(parsed, target_dir)
        try:
            image_id, duplicate = _insert_image(
                owner_id=user.id,
                original_filename=parsed.original_filename,
                stored_filename=parsed.stored_filename,
                size_bytes=parsed.size_bytes,
                md5=parsed.md5,
                sha256=parsed.sha256,
                meta=meta,
                pool_id=pool.id,
            )
        except psycopg.Error:
            discard_upload(parsed, target_dir)
            raise

        message = _success_message(duplicate)
        security.flash(request, "info" if duplicate else "success", message)
        if wants_json:
            return JSONResponse({"ok": True, "redirect": f"/images/{image_id}", "message": message})
        return RedirectResponse(f"/images/{image_id}", status_code=303)

    # ------------------------------------------------------------------
    # 断点续传 API
    # ------------------------------------------------------------------
    def _api_csrf(request: Request) -> None:
        expected = request.session.get("csrf")
        supplied = request.headers.get("x-csrf-token") or ""
        import hmac

        if not expected or not supplied or not hmac.compare_digest(str(expected), supplied):
            raise HTTPException(status_code=400, detail="会话已失效，请刷新页面后重试")

    def _session_row(session_id: str, user: CurrentUser) -> dict[str, Any]:
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM upload_sessions WHERE id = %s", (session_id,))
                row = cur.fetchone()
        if row is None or int(row["owner_id"]) != user.id:
            raise HTTPException(status_code=404, detail="上传会话不存在")
        return row

    @app.post("/api/uploads/init")
    async def upload_init(request: Request, user: CurrentUser = Depends(auth.require_user)):
        _api_csrf(request)
        try:
            payload = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="请求体必须是 JSON")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")

        filename = sanitize_filename(str(payload.get("filename") or ""))
        try:
            total_size = int(payload.get("size") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="文件大小不合法")
        if total_size <= 0:
            raise HTTPException(status_code=400, detail="文件为空")
        if total_size > config.MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"文件超过大小限制（{human_size(config.MAX_UPLOAD_BYTES)}）")

        try:
            requested_pool = int(payload.get("pool_id") or 0) or None
        except (TypeError, ValueError):
            requested_pool = None
        try:
            pool = pools.pick_upload_pool(requested_pool)
        except pools.PoolError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        usage = pools.disk_usage_for(pool)
        if usage.free < config.MIN_FREE_BYTES + total_size:
            raise HTTPException(status_code=507, detail="所选存储池空间不足，请更换存储池或联系管理员")

        meta = {
            "os_name": security.clean_text(payload.get("os_name"), 80),
            "os_version": security.clean_text(payload.get("os_version"), 80),
            "architecture": security.clean_text(payload.get("architecture"), 40),
            "description": security.clean_text(payload.get("description"), 1000),
        }
        chunk_size = config.CHUNK_SIZE
        total_chunks = max(1, math.ceil(total_size / chunk_size))

        # 同一用户、同名同大小的未完成会话直接复用，实现跨刷新续传
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT * FROM upload_sessions
                       WHERE owner_id = %s AND original_filename = %s AND total_size = %s
                         AND status = 'uploading'
                       ORDER BY updated_at DESC LIMIT 1""",
                    (user.id, filename, total_size),
                )
                existing = cur.fetchone()
                if existing is not None:
                    session_id = existing["id"]
                    chunk_size = int(existing["chunk_size"])
                    total_chunks = int(existing["total_chunks"])
                    cur.execute(
                        """UPDATE upload_sessions
                           SET os_name = %s, os_version = %s, architecture = %s, description = %s,
                               pool_id = %s, updated_at = now()
                           WHERE id = %s""",
                        (meta["os_name"], meta["os_version"], meta["architecture"], meta["description"], pool.id, session_id),
                    )
                else:
                    session_id = chunks.new_session_id()
                    cur.execute(
                        """INSERT INTO upload_sessions
                               (id, owner_id, original_filename, total_size, chunk_size, total_chunks,
                                os_name, os_version, architecture, description, pool_id)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                        (
                            session_id,
                            user.id,
                            filename,
                            total_size,
                            chunk_size,
                            total_chunks,
                            meta["os_name"],
                            meta["os_version"],
                            meta["architecture"],
                            meta["description"],
                            pool.id,
                        ),
                    )
        state = chunks.received_indexes(session_id, total_chunks)
        return JSONResponse(
            {
                "ok": True,
                "session_id": session_id,
                "chunk_size": chunk_size,
                "total_chunks": total_chunks,
                "total_size": total_size,
                "received": state.received,
                "uploaded_bytes": state.uploaded_bytes,
            }
        )

    @app.get("/api/uploads/{session_id}")
    async def upload_status(session_id: str, request: Request, user: CurrentUser = Depends(auth.require_user)):
        row = _session_row(session_id, user)
        total_chunks = int(row["total_chunks"])
        state = chunks.received_indexes(session_id, total_chunks)
        return JSONResponse(
            {
                "ok": True,
                "session_id": session_id,
                "status": row["status"],
                "chunk_size": int(row["chunk_size"]),
                "total_chunks": total_chunks,
                "received": state.received,
                "uploaded_bytes": state.uploaded_bytes,
            }
        )

    @app.put("/api/uploads/{session_id}/chunk/{index}")
    async def upload_chunk(
        session_id: str,
        index: int,
        request: Request,
        user: CurrentUser = Depends(auth.require_user),
    ):
        _api_csrf(request)
        row = _session_row(session_id, user)
        if row["status"] != "uploading":
            raise HTTPException(status_code=409, detail="该上传会话已结束")

        total_chunks = int(row["total_chunks"])
        chunk_size = int(row["chunk_size"])
        if index < 0 or index >= total_chunks:
            raise HTTPException(status_code=400, detail="分片序号超出范围")

        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > chunk_size:
            raise HTTPException(status_code=413, detail="分片超过允许大小")

        buffer = bytearray()
        async for piece in request.stream():
            buffer.extend(piece)
            if len(buffer) > chunk_size:
                raise HTTPException(status_code=413, detail="分片超过允许大小")
        if not buffer:
            raise HTTPException(status_code=400, detail="分片内容为空")

        written = chunks.write_chunk(session_id, index, bytes(buffer))
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE upload_sessions SET updated_at = now() WHERE id = %s", (session_id,))
        state = chunks.received_indexes(session_id, total_chunks)
        return JSONResponse(
            {
                "ok": True,
                "index": index,
                "written": written,
                "received": state.received,
                "uploaded_bytes": state.uploaded_bytes,
            }
        )

    @app.post("/api/uploads/{session_id}/complete")
    async def upload_complete(session_id: str, request: Request, user: CurrentUser = Depends(auth.require_user)):
        _api_csrf(request)
        row = _session_row(session_id, user)
        if row["status"] == "completed" and row["image_id"]:
            return JSONResponse(
                {"ok": True, "redirect": f"/images/{row['image_id']}", "message": "该文件已上传完成"}
            )
        if row["status"] != "uploading":
            raise HTTPException(status_code=409, detail="该上传会话已结束")

        total_chunks = int(row["total_chunks"])
        total_size = int(row["total_size"])
        state = chunks.received_indexes(session_id, total_chunks)
        missing = [i for i in range(total_chunks) if i not in set(state.received)]
        if missing:
            return JSONResponse(
                {"ok": False, "error": "仍有分片未上传", "missing": missing[:50], "received": state.received},
                status_code=400,
            )

        suffix = Path(row["original_filename"]).suffix.lower()
        if not suffix or len(suffix) > 12 or not suffix[1:].isalnum():
            suffix = ""
        stored_filename = f"{uuid.uuid4().hex}{suffix}"
        try:
            pool = pools.get_pool(row.get("pool_id")) or pools.pick_upload_pool(None)
        except pools.PoolError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        final_path = pools.ensure_pool_dir(pool) / stored_filename

        try:
            size, md5, sha256 = chunks.merge_chunks(session_id, total_chunks, final_path)
        except chunks.ChunkMismatch as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if size != total_size:
            try:
                final_path.unlink()
            except FileNotFoundError:
                pass
            raise HTTPException(status_code=400, detail="拼接后的文件大小与声明不一致")

        meta = {
            "os_name": row["os_name"],
            "os_version": row["os_version"],
            "architecture": row["architecture"],
            "description": row["description"],
        }
        try:
            image_id, duplicate = _insert_image(
                owner_id=user.id,
                original_filename=row["original_filename"],
                stored_filename=stored_filename,
                size_bytes=size,
                md5=md5,
                sha256=sha256,
                meta=meta,
                pool_id=pool.id,
            )
        except psycopg.Error:
            try:
                final_path.unlink()
            except FileNotFoundError:
                pass
            raise

        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE upload_sessions
                       SET status = 'completed', image_id = %s, updated_at = now()
                       WHERE id = %s""",
                    (image_id, session_id),
                )
        chunks.cleanup_session(session_id)
        message = _success_message(duplicate)
        security.flash(request, "info" if duplicate else "success", message)
        return JSONResponse({"ok": True, "redirect": f"/images/{image_id}", "message": message})

    @app.delete("/api/uploads/{session_id}")
    async def upload_cancel(session_id: str, request: Request, user: CurrentUser = Depends(auth.require_user)):
        _api_csrf(request)
        row = _session_row(session_id, user)
        if row["status"] == "uploading":
            with db.get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE upload_sessions SET status = 'cancelled', updated_at = now() WHERE id = %s",
                        (session_id,),
                    )
        chunks.cleanup_session(session_id)
        return JSONResponse({"ok": True})

    @app.get("/images/{image_id}", response_class=HTMLResponse)
    async def image_detail(request: Request, image_id: int, user: CurrentUser = Depends(auth.require_user)):
        row = _get_image(image_id, with_owner=True, owner_id=None if user.is_admin else user.id)
        if row is None:
            raise HTTPException(status_code=404, detail="镜像不存在")
        duplicates = _get_db_rows(
            "SELECT id, original_filename FROM images WHERE md5 = %s AND id != %s AND owner_id = %s ORDER BY id",
            (row["md5"], image_id, row["owner_id"]),
        )
        return render(
            request,
            "image_detail.html",
            image=row,
            duplicates=duplicates,
            can_delete=user.is_admin or row["owner_id"] == user.id,
        )

    @app.get("/images/{image_id}/download")
    async def image_download(request: Request, image_id: int, user: CurrentUser = Depends(auth.require_user)):
        row = _get_image(image_id, owner_id=None if user.is_admin else user.id)
        if row is None:
            raise HTTPException(status_code=404, detail="镜像不存在")
        path = _safe_image_path(row["stored_filename"], row.get("pool_id"))
        if path is None:
            raise HTTPException(status_code=410, detail="镜像文件已丢失")
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE images SET download_count = download_count + 1 WHERE id = %s", (image_id,))
        response = FileResponse(
            path,
            media_type="application/octet-stream",
            filename=row["original_filename"],
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.post("/images/{image_id}/delete")
    async def image_delete(request: Request, image_id: int, user: CurrentUser = Depends(auth.require_user)):
        await security.form_with_csrf(request)
        row = _get_image(image_id)
        if row is None:
            raise HTTPException(status_code=404, detail="镜像不存在")
        if not (user.is_admin or row["owner_id"] == user.id):
            raise HTTPException(status_code=403, detail="没有权限删除该镜像")
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM images WHERE id = %s", (image_id,))
        path = _safe_image_path(row["stored_filename"], row.get("pool_id"))
        if path is not None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        security.flash(request, "success", f"已删除镜像 {row['original_filename']}")
        return RedirectResponse("/images", status_code=303)

    # ------------------------------------------------------------------
    # 个人设置
    # ------------------------------------------------------------------
    @app.get("/account", response_class=HTMLResponse)
    async def account_page(request: Request, user: CurrentUser = Depends(auth.require_user)):
        stats = _stats_for_user(user.id)
        return render(
            request,
            "account.html",
            stats=stats,
            force=request.query_params.get("force") == "1",
        )

    @app.post("/account")
    async def account_update(request: Request, user: CurrentUser = Depends(auth.require_user)):
        form = await security.form_with_csrf(request)
        name = security.clean_text(form.get("name"), 60)
        department = security.clean_text(form.get("department"), 80)
        email = security.normalize_email(form.get("email"))
        errors: list[str] = []
        if not name:
            errors.append("姓名不能为空")
        if not security.is_valid_email(email):
            errors.append("邮箱格式不正确")
        if not errors:
            with db.get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id FROM users WHERE lower(email) = lower(%s) AND id != %s", (email, user.id)
                    )
                    if cur.fetchone():
                        errors.append("该邮箱已被其他账号使用")
                    else:
                        cur.execute(
                            "UPDATE users SET name = %s, department = %s, email = %s WHERE id = %s",
                            (name, department, email, user.id),
                        )
        if errors:
            for message in errors:
                security.flash(request, "error", message)
        else:
            security.flash(request, "success", "资料已更新")
        return RedirectResponse("/account", status_code=303)

    @app.post("/account/password")
    async def account_password(request: Request, user: CurrentUser = Depends(auth.require_user)):
        form = await security.form_with_csrf(request)
        current = str(form.get("current_password") or "")
        new = str(form.get("new_password") or "")
        confirm = str(form.get("new_password_confirm") or "")

        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT password_hash FROM users WHERE id = %s", (user.id,))
                row = cur.fetchone()
        problem = security.password_problem(new)
        if row is None:
            raise HTTPException(status_code=401, detail="请重新登录")
        if not security.verify_password(current, row["password_hash"]):
            problem = "当前密码不正确"
        elif new != confirm:
            problem = "两次输入的新密码不一致"
        elif current == new:
            problem = "新密码不能与当前密码相同"

        if problem:
            if user.must_change_password:
                security.flash(request, "error", problem)
                return RedirectResponse("/account?force=1", status_code=303)
            security.flash(request, "error", problem)
            return RedirectResponse("/account", status_code=303)

        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE users SET password_hash = %s, must_change_password = FALSE WHERE id = %s",
                    (security.hash_password(new), user.id),
                )
        security.flash(request, "success", "密码已更新")
        return RedirectResponse("/overview", status_code=303)

    # ------------------------------------------------------------------
    # 概览（所有登录用户可见）
    # ------------------------------------------------------------------
    @app.get("/overview", response_class=HTMLResponse)
    async def overview(request: Request, user: CurrentUser = Depends(auth.require_user)):
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS c FROM images WHERE owner_id = %s", (user.id,))
                images_total = cur.fetchone()["c"]
                cur.execute(
                    "SELECT COALESCE(SUM(size_bytes), 0) AS s FROM images WHERE owner_id = %s",
                    (user.id,),
                )
                bytes_total = cur.fetchone()["s"]
                cur.execute(
                    "SELECT COALESCE(SUM(download_count), 0) AS s FROM images WHERE owner_id = %s",
                    (user.id,),
                )
                downloads_total = cur.fetchone()["s"]
                cur.execute(
                    "SELECT COUNT(DISTINCT owner_id) AS c FROM images WHERE owner_id = %s",
                    (user.id,),
                )
                uploader_total = cur.fetchone()["c"]
                cur.execute(
                    """SELECT COALESCE(NULLIF(i.os_name, ''), '未填写') AS label, COUNT(*) AS value
                       FROM images i WHERE i.owner_id = %s GROUP BY 1 ORDER BY 2 DESC, 1""",
                    (user.id,),
                )
                os_rows = cur.fetchall()
                cur.execute(
                    """SELECT COALESCE(NULLIF(u.department, ''), '未填写') AS label,
                              COUNT(i.id) AS value
                       FROM users u JOIN images i ON i.owner_id = u.id
                       WHERE i.owner_id = %s GROUP BY 1 ORDER BY 2 DESC, 1""",
                    (user.id,),
                )
                dept_rows = cur.fetchall()
                cur.execute(
                    """SELECT i.*, u.name AS owner_name, u.department AS owner_department,
                              p.name AS pool_name
                       FROM images i JOIN users u ON u.id = i.owner_id
                       LEFT JOIN storage_pools p ON p.id = i.pool_id
                       WHERE i.owner_id = %s
                       ORDER BY i.uploaded_at DESC, i.id DESC LIMIT 8""",
                    (user.id,),
                )
                recent = cur.fetchall()
                cur.execute(
                    """SELECT i.*, u.name AS owner_name, u.department AS owner_department,
                              p.name AS pool_name
                       FROM images i JOIN users u ON u.id = i.owner_id
                       LEFT JOIN storage_pools p ON p.id = i.pool_id
                       WHERE i.owner_id = %s
                       ORDER BY i.uploaded_at DESC, i.id DESC LIMIT 5""",
                    (user.id,),
                )
                mine = cur.fetchall()
        stats = _stats_for_user(user.id)
        return render(
            request,
            "overview.html",
            images_total=images_total,
            bytes_total=bytes_total,
            downloads_total=downloads_total,
            uploader_total=uploader_total,
            recent=recent,
            mine=mine,
            stats=stats,
            chart_os=charts.donut(os_rows, fmt=lambda v: f"{v:,.0f} 个", center_label="镜像总数"),
            chart_dept=charts.donut(dept_rows, fmt=lambda v: f"{v:,.0f} 个", center_label="上传统计"),
        )

    # ------------------------------------------------------------------
    # 管理后台
    # ------------------------------------------------------------------
    @app.get("/admin", response_class=HTMLResponse)
    async def admin_dashboard(request: Request, user: CurrentUser = Depends(auth.require_admin)):
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS c FROM users")
                users_total = cur.fetchone()["c"]
                cur.execute("SELECT COUNT(*) AS c FROM users WHERE is_active = TRUE")
                users_active = cur.fetchone()["c"]
                cur.execute("SELECT COUNT(*) AS c FROM users WHERE role = 'admin'")
                admins = cur.fetchone()["c"]
                cur.execute("SELECT COUNT(*) AS c FROM images")
                images_total = cur.fetchone()["c"]
                cur.execute("SELECT COALESCE(SUM(size_bytes), 0) AS s FROM images")
                bytes_total = cur.fetchone()["s"]
                cur.execute("SELECT COALESCE(SUM(download_count), 0) AS s FROM images")
                downloads_total = cur.fetchone()["s"]
                cur.execute(
                    """SELECT i.*, u.name AS owner_name, u.department AS owner_department,
                              p.name AS pool_name
                       FROM images i JOIN users u ON u.id = i.owner_id
                       LEFT JOIN storage_pools p ON p.id = i.pool_id
                       ORDER BY i.uploaded_at DESC, i.id DESC LIMIT 5"""
                )
                recent = cur.fetchall()
                cur.execute(
                    """SELECT COALESCE(NULLIF(u.department, ''), '未填写') AS label,
                              COUNT(i.id) AS value
                       FROM users u JOIN images i ON i.owner_id = u.id
                       GROUP BY 1 ORDER BY 2 DESC, 1"""
                )
                upload_by_dept = cur.fetchall()
                cur.execute(
                    """SELECT i.original_filename AS label, i.download_count AS value
                       FROM images i ORDER BY i.download_count DESC, i.id LIMIT 6"""
                )
                download_top = cur.fetchall()
                cur.execute(
                    """SELECT COALESCE(NULLIF(i.os_name, ''), '未填写') AS label, COUNT(*) AS value
                       FROM images i GROUP BY 1 ORDER BY 2 DESC, 1"""
                )
                os_rows = cur.fetchall()
                cur.execute(
                    """SELECT COALESCE(p.name, '未分配') AS label,
                              COALESCE(SUM(i.size_bytes), 0) AS value
                       FROM images i LEFT JOIN storage_pools p ON p.id = i.pool_id
                       GROUP BY 1 ORDER BY 2 DESC, 1"""
                )
                pool_rows = cur.fetchall()

        pools_overview = _pools_overview()
        pool_disk_total = sum(item["disk_total"] for item in pools_overview)
        pool_disk_free = sum(item["disk_free"] for item in pools_overview)

        return render(
            request,
            "admin/dashboard.html",
            users_total=users_total,
            users_active=users_active,
            admins=admins,
            images_total=images_total,
            bytes_total=bytes_total,
            downloads_total=downloads_total,
            recent=recent,
            pools_overview=pools_overview,
            pool_count=len(pools_overview),
            pool_disk_total=pool_disk_total,
            pool_disk_free=pool_disk_free,
            chart_upload=charts.donut(
                upload_by_dept, fmt=lambda v: f"{v:,.0f} 个", center_label="镜像总数"
            ),
            chart_download=charts.donut(
                download_top, fmt=lambda v: f"{v:,.0f} 次", center_label="累计下载"
            ),
            chart_os=charts.donut(os_rows, fmt=lambda v: f"{v:,.0f} 个", center_label="镜像类型"),
            chart_pool=charts.donut(
                pool_rows, fmt=human_size, center_label="占用空间"
            ),
        )

    @app.get("/admin/storage", response_class=HTMLResponse)
    async def admin_storage(request: Request, user: CurrentUser = Depends(auth.require_admin)):
        return render(
            request,
            "admin/storage.html",
            pools_overview=_pools_overview(),
            error=None,
            form={},
        )

    @app.post("/admin/storage/pools")
    async def admin_storage_create(request: Request, user: CurrentUser = Depends(auth.require_admin)):
        form = await security.form_with_csrf(request)
        try:
            pools.create_pool(
                security.clean_text(form.get("name"), 60),
                form.get("path"),
            )
        except pools.PoolError as exc:
            security.flash(request, "error", str(exc))
            return RedirectResponse("/admin/storage", status_code=303)
        security.flash(request, "success", "存储池已新增")
        return RedirectResponse("/admin/storage", status_code=303)

    @app.post("/admin/storage/pools/{pool_id}")
    async def admin_storage_update(
        request: Request, pool_id: int, user: CurrentUser = Depends(auth.require_admin)
    ):
        form = await security.form_with_csrf(request)
        try:
            pools.update_pool(
                pool_id,
                name=security.clean_text(form.get("name"), 60),
                is_active=form.get("is_active") == "on",
            )
        except pools.PoolError as exc:
            security.flash(request, "error", str(exc))
            return RedirectResponse("/admin/storage", status_code=303)
        security.flash(request, "success", "存储池已更新")
        return RedirectResponse("/admin/storage", status_code=303)

    @app.post("/admin/storage/pools/{pool_id}/default")
    async def admin_storage_default(
        request: Request, pool_id: int, user: CurrentUser = Depends(auth.require_admin)
    ):
        await security.form_with_csrf(request)
        try:
            pools.set_default(pool_id)
        except pools.PoolError as exc:
            security.flash(request, "error", str(exc))
            return RedirectResponse("/admin/storage", status_code=303)
        security.flash(request, "success", "默认存储池已切换")
        return RedirectResponse("/admin/storage", status_code=303)

    @app.post("/admin/storage/pools/{pool_id}/delete")
    async def admin_storage_delete(
        request: Request, pool_id: int, user: CurrentUser = Depends(auth.require_admin)
    ):
        await security.form_with_csrf(request)
        try:
            pools.delete_pool(pool_id)
        except pools.PoolError as exc:
            security.flash(request, "error", str(exc))
            return RedirectResponse("/admin/storage", status_code=303)
        security.flash(request, "success", "存储池已删除")
        return RedirectResponse("/admin/storage", status_code=303)

    @app.get("/admin/users", response_class=HTMLResponse)
    async def admin_users(request: Request, user: CurrentUser = Depends(auth.require_admin)):
        q = security.clean_text(request.query_params.get("q"), 100)
        page = _int_param(request.query_params.get("page"), 1)
        where = ""
        params: list[Any] = []
        if q:
            pattern = like_pattern(q)
            where = (
                "WHERE u.name ILIKE %s ESCAPE '\\' OR u.email ILIKE %s ESCAPE '\\' "
                "OR u.department ILIKE %s ESCAPE '\\'"
            )
            params = [pattern, pattern, pattern]
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS c FROM users u {where}", params)
                total = cur.fetchone()["c"]
                pagination = paginate(total, page, config.PER_PAGE)
                cur.execute(
                    f"""SELECT u.*, COUNT(i.id) AS image_count,
                               COALESCE(SUM(i.size_bytes), 0) AS total_bytes
                        FROM users u LEFT JOIN images i ON i.owner_id = u.id
                        {where}
                        GROUP BY u.id
                        ORDER BY u.created_at DESC, u.id DESC
                        LIMIT %s OFFSET %s""",
                    params + [config.PER_PAGE, pagination["offset"]],
                )
                rows = cur.fetchall()
        qs = urlencode({"q": q}) if q else ""
        return render(request, "admin/users.html", users=rows, q=q, pagination=pagination, base_qs=qs)

    @app.get("/admin/users/new", response_class=HTMLResponse)
    async def admin_user_new(request: Request, user: CurrentUser = Depends(auth.require_admin)):
        return render(request, "admin/user_form.html", mode="new", target=None, form={})

    @app.post("/admin/users/new")
    async def admin_user_create(request: Request, user: CurrentUser = Depends(auth.require_admin)):
        form = await security.form_with_csrf(request)
        data = {
            "email": security.normalize_email(form.get("email")),
            "name": security.clean_text(form.get("name"), 60),
            "department": security.clean_text(form.get("department"), 80),
        }
        role = "admin" if form.get("role") == "admin" else "user"
        password = str(form.get("password") or "")
        confirm = str(form.get("password_confirm") or "")
        error = _validate_registration(data, password, confirm)
        if error is None:
            with db.get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM users WHERE lower(email) = lower(%s)", (data["email"],))
                    if cur.fetchone():
                        error = "该邮箱已存在"
                    else:
                        cur.execute(
                            """INSERT INTO users (email, name, department, password_hash, role,
                                                  is_active, must_change_password, created_at)
                               VALUES (%s, %s, %s, %s, %s, TRUE, TRUE, now())""",
                            (
                                data["email"],
                                data["name"],
                                data["department"],
                                security.hash_password(password),
                                role,
                            ),
                        )
        if error:
            security.flash(request, "error", error)
            return render(request, "admin/user_form.html", mode="new", target=None, form=data, status_code=400)
        security.flash(request, "success", f"已创建用户 {data['name']}（{data['email']}），首次登录需修改密码")
        return RedirectResponse("/admin/users", status_code=303)

    @app.get("/admin/users/{target_id}/edit", response_class=HTMLResponse)
    async def admin_user_edit(request: Request, target_id: int, user: CurrentUser = Depends(auth.require_admin)):
        target = auth.get_user_by_id(target_id)
        if target is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        return render(request, "admin/user_form.html", mode="edit", target=target, form={})

    @app.post("/admin/users/{target_id}/edit")
    async def admin_user_update(request: Request, target_id: int, user: CurrentUser = Depends(auth.require_admin)):
        form = await security.form_with_csrf(request)
        target = auth.get_user_by_id(target_id)
        if target is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        name = security.clean_text(form.get("name"), 60)
        department = security.clean_text(form.get("department"), 80)
        email = security.normalize_email(form.get("email"))
        role = "admin" if form.get("role") == "admin" else "user"
        is_active = form.get("is_active") == "on"
        errors: list[str] = []
        if not name:
            errors.append("姓名不能为空")
        if not security.is_valid_email(email):
            errors.append("邮箱格式不正确")
        if target.id == user.id and role != "admin":
            errors.append("不能取消自己的管理员权限")
        if target.id == user.id and not is_active:
            errors.append("不能停用当前登录账号")

        with db.get_db() as conn:
            with conn.cursor() as cur:
                if email:
                    cur.execute(
                        "SELECT id FROM users WHERE lower(email) = lower(%s) AND id != %s",
                        (email, target.id),
                    )
                    if cur.fetchone():
                        errors.append("该邮箱已被其他账号使用")
                if not errors and target.role == "admin" and (role != "admin" or not is_active):
                    cur.execute(
                        "SELECT COUNT(*) AS c FROM users WHERE role = 'admin' AND is_active = TRUE AND id != %s",
                        (target.id,),
                    )
                    if cur.fetchone()["c"] == 0:
                        errors.append("系统至少需要保留一个启用状态的管理员")
                if not errors:
                    cur.execute(
                        """UPDATE users SET name = %s, department = %s, email = %s, role = %s, is_active = %s
                           WHERE id = %s""",
                        (name, department, email, role, is_active, target.id),
                    )
        if errors:
            for message in errors:
                security.flash(request, "error", message)
            return render(
                request,
                "admin/user_form.html",
                mode="edit",
                target=auth.get_user_by_id(target_id),
                form={"name": name, "department": department, "email": email, "role": role},
                status_code=400,
            )
        security.flash(request, "success", f"已更新用户 {name}")
        return RedirectResponse("/admin/users", status_code=303)

    @app.post("/admin/users/{target_id}/password")
    async def admin_user_password(request: Request, target_id: int, user: CurrentUser = Depends(auth.require_admin)):
        form = await security.form_with_csrf(request)
        target = auth.get_user_by_id(target_id)
        if target is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        password = str(form.get("password") or "")
        problem = security.password_problem(password)
        if problem:
            security.flash(request, "error", problem)
            return RedirectResponse(f"/admin/users/{target_id}/edit", status_code=303)
        with db.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE users SET password_hash = %s, must_change_password = TRUE WHERE id = %s",
                    (security.hash_password(password), target_id),
                )
        security.flash(request, "success", f"已重置 {target.name} 的密码，下次登录需修改")
        return RedirectResponse(f"/admin/users/{target_id}/edit", status_code=303)

    @app.post("/admin/users/{target_id}/delete")
    async def admin_user_delete(request: Request, target_id: int, user: CurrentUser = Depends(auth.require_admin)):
        await security.form_with_csrf(request)
        target = auth.get_user_by_id(target_id)
        if target is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        if target.id == user.id:
            raise HTTPException(status_code=400, detail="不能删除当前登录账号")
        with db.get_db() as conn:
            with conn.cursor() as cur:
                if target.role == "admin":
                    cur.execute(
                        "SELECT COUNT(*) AS c FROM users WHERE role = 'admin' AND is_active = TRUE AND id != %s",
                        (target.id,),
                    )
                    if cur.fetchone()["c"] == 0:
                        raise HTTPException(status_code=400, detail="系统至少需要保留一个启用状态的管理员")
                cur.execute("SELECT stored_filename, pool_id FROM images WHERE owner_id = %s", (target_id,))
                files = cur.fetchall()
                cur.execute("DELETE FROM users WHERE id = %s", (target_id,))
        removed = 0
        for row in files:
            path = _safe_image_path(row["stored_filename"], row["pool_id"])
            if path is not None:
                try:
                    path.unlink()
                    removed += 1
                except FileNotFoundError:
                    pass
        security.flash(request, "success", f"已删除用户 {target.name} 及其 {removed} 个镜像")
        return RedirectResponse("/admin/users", status_code=303)

    @app.get("/admin/images", response_class=HTMLResponse)
    async def admin_images(request: Request, user: CurrentUser = Depends(auth.require_admin)):
        q = security.clean_text(request.query_params.get("q"), 100)
        page = _int_param(request.query_params.get("page"), 1)
        systems = _multi_param(request.query_params, "system", 60)
        archs = _multi_param(request.query_params, "arch", 40)
        departments = _multi_param(request.query_params, "department", 60)
        pools_sel = _multi_param(request.query_params, "pool", 12, digits=True)
        sort = request.query_params.get("sort", "new")
        if sort not in {"new", "old", "size", "downloads", "name"}:
            sort = "new"

        total, rows = _query_images(
            search=q,
            page=page,
            os_names=systems,
            archs=archs,
            departments=departments,
            pool_ids=[int(v) for v in pools_sel],
            sort=sort,
        )
        pagination = paginate(total, page, config.PER_PAGE)
        selected = {
            "system": systems,
            "arch": archs,
            "department": departments,
            "pool": pools_sel,
        }
        filters = {"q": q, "sort": sort, **selected}
        base_pairs: list[tuple[str, str]] = []
        if q:
            base_pairs.append(("q", q))
        for key, values in selected.items():
            base_pairs.extend((key, value) for value in values)
        if sort != "new":
            base_pairs.append(("sort", sort))
        return render(
            request,
            "admin/images.html",
            images=rows,
            q=q,
            filters=filters,
            selected=selected,
            active_filter_count=sum(len(v) for v in selected.values()),
            options=_filter_options(),
            pagination=pagination,
            base_qs=urlencode(base_pairs),
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        try:
            with db.get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
        except Exception:
            logger.exception("健康检查失败")
            return JSONResponse({"status": "error", "database": "down"}, status_code=503)
        return JSONResponse({"status": "ok", "database": "up"})

    # ------------------------------------------------------------------
    # 错误页
    # ------------------------------------------------------------------
    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        if exc.status_code == status.HTTP_401_UNAUTHORIZED and request.method in {"GET", "HEAD"} and _wants_html(request):
            return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
        if not _wants_html(request):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        try:
            return render(
                request,
                "error.html",
                status_code=exc.status_code,
                message=str(exc.detail),
                show_nav=True,
            )
        except Exception:  # pragma: no cover - 模板缺失时的兜底
            return HTMLResponse(f"<h1>{exc.status_code}</h1><p>{exc.detail}</p>", status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        return JSONResponse({"detail": exc.errors()}, status_code=400)

    return app


# --------------------------------------------------------------------------
# 查询辅助
# --------------------------------------------------------------------------
def _wants_html(request: Request) -> bool:
    if request.url.path.startswith("/api/"):
        return False
    accept = request.headers.get("accept", "")
    return "text/html" in accept or "*/*" in accept or not accept


def _int_param(value: str | None, default: int) -> int:
    try:
        parsed = int(value or default)
    except (TypeError, ValueError):
        return default
    return max(1, parsed)


def _pools_overview() -> list[dict[str, Any]]:
    """存储池列表 + 每个池的镜像数、占用与磁盘余量。"""
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT p.id, p.name, p.path, p.is_default, p.is_active, p.created_at,
                          COUNT(i.id) AS image_count,
                          COALESCE(SUM(i.size_bytes), 0) AS image_bytes
                   FROM storage_pools p LEFT JOIN images i ON i.pool_id = p.id
                   GROUP BY p.id ORDER BY p.is_default DESC, p.id"""
            )
            rows = cur.fetchall()

    overview: list[dict[str, Any]] = []
    for row in rows:
        pool = pools.Pool(
            id=int(row["id"]),
            name=str(row["name"]),
            path=str(row["path"]),
            is_default=bool(row["is_default"]),
            is_active=bool(row["is_active"]),
            created_at=row.get("created_at"),
        )
        disk = pools.disk_usage_for(pool)
        image_bytes = int(row["image_bytes"])
        fill = (image_bytes / disk.total * 100) if disk.total else 0.0
        overview.append(
            {
                "pool": pool,
                "image_count": int(row["image_count"]),
                "image_bytes": image_bytes,
                "disk_total": disk.total,
                "disk_used": disk.used,
                "disk_free": disk.free,
                "exists": pool.directory.exists(),
                "fill_pct": min(100.0, fill),
            }
        )
    return overview


def _get_db_rows(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def _get_image(
    image_id: int,
    *,
    with_owner: bool = False,
    owner_id: int | None = None,
) -> dict[str, Any] | None:
    if with_owner:
        sql = (
            "SELECT i.*, u.name AS owner_name, u.email AS owner_email, "
            "u.department AS owner_department, "
            "p.name AS pool_name, p.path AS pool_path FROM images i "
            "JOIN users u ON u.id = i.owner_id "
            "LEFT JOIN storage_pools p ON p.id = i.pool_id WHERE i.id = %s"
        )
    else:
        sql = (
            "SELECT i.*, p.name AS pool_name, p.path AS pool_path FROM images i "
            "LEFT JOIN storage_pools p ON p.id = i.pool_id WHERE i.id = %s"
        )
    params: tuple[Any, ...] = (image_id,)
    if owner_id is not None:
        sql += " AND i.owner_id = %s"
        params += (owner_id,)
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()


def _insert_image(
    *,
    owner_id: int,
    original_filename: str,
    stored_filename: str,
    size_bytes: int,
    md5: str,
    sha256: str,
    meta: dict[str, str],
    pool_id: int | None = None,
) -> tuple[int, dict[str, Any] | None]:
    """写入镜像记录，返回 (新 ID, 首个 MD5 相同的其它记录或 None)。"""
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, original_filename FROM images WHERE md5 = %s AND owner_id = %s ORDER BY id LIMIT 1",
                (md5, owner_id),
            )
            duplicate = cur.fetchone()
            cur.execute(
                """INSERT INTO images (owner_id, original_filename, stored_filename, size_bytes,
                                       md5, sha256, os_name, os_version, architecture,
                                       description, uploaded_at, pool_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), %s)
                   RETURNING id""",
                (
                    owner_id,
                    original_filename,
                    stored_filename,
                    size_bytes,
                    md5,
                    sha256,
                    meta.get("os_name", ""),
                    meta.get("os_version", ""),
                    meta.get("architecture", ""),
                    meta.get("description", ""),
                    pool_id,
                ),
            )
            image_id = int(cur.fetchone()["id"])
    return image_id, duplicate


def _success_message(duplicate: dict[str, Any] | None) -> str:
    if duplicate:
        return f"上传成功。注意：该文件与 #{duplicate['id']}（{duplicate['original_filename']}）MD5 相同。"
    return "镜像上传成功"


def _safe_image_path(stored_filename: str, pool_id: int | None = None) -> Path | None:
    return pools.resolve_image_path(stored_filename, pool_id)


def _query_images(
    *,
    search: str = "",
    page: int = 1,
    owner_id: int | None = None,
    os_names: list[str] | None = None,
    archs: list[str] | None = None,
    departments: list[str] | None = None,
    pool_ids: list[int] | None = None,
    sort: str = "new",
) -> tuple[int, list[dict[str, Any]]]:
    where: list[str] = []
    params: list[Any] = []
    if owner_id is not None:
        where.append("i.owner_id = %s")
        params.append(owner_id)
    if search:
        pattern = like_pattern(search)
        where.append(
            "(i.original_filename ILIKE %s ESCAPE '\\' OR i.md5 ILIKE %s ESCAPE '\\' "
            "OR i.os_name ILIKE %s ESCAPE '\\' OR i.os_version ILIKE %s ESCAPE '\\' "
            "OR i.description ILIKE %s ESCAPE '\\' "
            "OR u.name ILIKE %s ESCAPE '\\' OR u.department ILIKE %s ESCAPE '\\')"
        )
        params.extend([pattern] * 7)
    if os_names:
        where.append("i.os_name = ANY(%s)")
        params.append(os_names)
    if archs:
        where.append("i.architecture = ANY(%s)")
        params.append(archs)
    if departments:
        where.append("COALESCE(NULLIF(u.department, ''), '未填写') = ANY(%s)")
        params.append(departments)
    if pool_ids:
        where.append("i.pool_id = ANY(%s)")
        params.append(pool_ids)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    order_sql = {
        "size": "i.size_bytes DESC, i.id DESC",
        "downloads": "i.download_count DESC, i.id DESC",
        "name": "i.original_filename ASC, i.id DESC",
        "old": "i.uploaded_at ASC, i.id ASC",
    }.get(sort, "i.uploaded_at DESC, i.id DESC")
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) AS c FROM images i JOIN users u ON u.id = i.owner_id {where_sql}",
                params,
            )
            total = cur.fetchone()["c"]
            pagination = paginate(total, page, config.PER_PAGE)
            cur.execute(
                f"""SELECT i.*, u.name AS owner_name, u.department AS owner_department,
                           p.name AS pool_name, p.path AS pool_path
                    FROM images i JOIN users u ON u.id = i.owner_id
                    LEFT JOIN storage_pools p ON p.id = i.pool_id
                    {where_sql}
                    ORDER BY {order_sql}
                    LIMIT %s OFFSET %s""",
                params + [config.PER_PAGE, pagination["offset"]],
            )
            rows = cur.fetchall()
    return total, rows


def _multi_param(params: Any, name: str, limit: int, *, digits: bool = False) -> list[str]:
    values: list[str] = []
    for raw in params.getlist(name):
        value = raw.strip() if digits else security.clean_text(raw, limit)
        if not value or value in values:
            continue
        if digits and not value.isdigit():
            continue
        values.append(value)
        if len(values) >= 25:
            break
    return values


def _filter_options(owner_id: int | None = None) -> dict[str, Any]:
    """下拉筛选的可选值与显示文本，均来自现有数据。"""
    with db.get_db() as conn:
        with conn.cursor() as cur:
            image_scope = " AND i.owner_id = %s" if owner_id is not None else ""
            image_params = (owner_id,) if owner_id is not None else ()
            cur.execute(
                f"SELECT DISTINCT i.os_name FROM images i WHERE i.os_name <> ''{image_scope} ORDER BY i.os_name",
                image_params,
            )
            systems = [row["os_name"] for row in cur.fetchall()]
            cur.execute(
                f"SELECT DISTINCT i.architecture FROM images i WHERE i.architecture <> ''{image_scope} ORDER BY i.architecture",
                image_params,
            )
            archs = [row["architecture"] for row in cur.fetchall()]
            cur.execute(
                """SELECT DISTINCT COALESCE(NULLIF(u.department, ''), '未填写') AS label
                   FROM users u JOIN images i ON i.owner_id = u.id
                   {scope} ORDER BY label""".format(
                    scope="WHERE i.owner_id = %s" if owner_id is not None else ""
                ),
                image_params,
            )
            departments = [row["label"] for row in cur.fetchall()]
            if owner_id is None:
                cur.execute("SELECT id, name FROM storage_pools ORDER BY is_default DESC, id ASC")
            else:
                cur.execute(
                    """SELECT DISTINCT p.id, p.name FROM storage_pools p
                       JOIN images i ON i.pool_id = p.id
                       WHERE i.owner_id = %s ORDER BY p.id ASC""",
                    (owner_id,),
                )
            pool_rows = cur.fetchall()
    return {
        "systems": [{"value": v, "label": v} for v in systems],
        "archs": [{"value": v, "label": v} for v in archs],
        "departments": [{"value": v, "label": v} for v in departments],
        "pools": [{"value": str(row["id"]), "label": row["name"]} for row in pool_rows],
    }


def _stats_for_user(user_id: int) -> dict[str, Any]:
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT COUNT(*) AS image_count, COALESCE(SUM(size_bytes), 0) AS total_bytes,
                          COALESCE(SUM(download_count), 0) AS downloads
                   FROM images WHERE owner_id = %s""",
                (user_id,),
            )
            row = cur.fetchone()
    return row or {"image_count": 0, "total_bytes": 0, "downloads": 0}


def _validate_registration(data: dict[str, str], password: str, confirm: str) -> str | None:
    if not data["name"]:
        return "姓名不能为空"
    if not data["department"]:
        return "部门不能为空"
    if not security.is_valid_email(data["email"]):
        return "邮箱格式不正确"
    problem = security.password_problem(password)
    if problem:
        return problem
    if password != confirm:
        return "两次输入的密码不一致"
    return None


# --------------------------------------------------------------------------
# 登录失败限速（进程内，单实例部署）
# --------------------------------------------------------------------------
_FAIL_WINDOW = 900
_MAX_FAILS = 8
_failures: dict[str, list[float]] = {}


def _now() -> float:
    import time

    return time.monotonic()


def _too_many_failures(key: str) -> bool:
    from time import monotonic

    cutoff = monotonic() - _FAIL_WINDOW
    attempts = [t for t in _failures.get(key, []) if t >= cutoff]
    _failures[key] = attempts
    return len(attempts) >= _MAX_FAILS


def _record_failure(key: str) -> None:
    _failures.setdefault(key, []).append(_now())
    if len(_failures) > 5000:
        for stale in list(_failures)[:1000]:
            if not _too_many_failures(stale):
                _failures.pop(stale, None)


def _clear_failures(key: str) -> None:
    _failures.pop(key, None)


app = create_app()
