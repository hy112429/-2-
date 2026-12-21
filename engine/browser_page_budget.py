"""只约束客户端新建标签；已有页面和保护页不因额度而被关闭。"""

from contextlib import contextmanager
import threading
from playwright.sync_api import BrowserContext

try:
    from .media_work_slot import file_work_slot
except ImportError:
    from media_work_slot import file_work_slot


MAX_AUTOMATIC_PAGES = 4
_creation_lock = threading.RLock()
_state = threading.local()


class BrowserPageCapacityError(RuntimeError):
    classification = "BROWSER_PAGE_LIMIT"

    def __init__(self):
        super().__init__("BROWSER_PAGE_LIMIT：当前账号标签已达4个，现有页面受保护；未新开页面，原任务等待释放空闲标签后继续")


def page_capacity_error(error):
    """原导航恢复可能包装异常；容量原因不能变成商品不合格。"""
    seen = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, BrowserPageCapacityError):
            return error
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return None


def _check_capacity(context):
    if isinstance(context, BrowserContext):
        # 不同 CDP 进程中的 context.pages 可能尚未收到 page 事件。
        # 在共同创建锁内回读浏览器真实 targets，避免同时把第4页变成第5页。
        browser = context.browser
        session = browser.new_browser_cdp_session() if browser else context.new_cdp_session(context.pages[0])
        try:
            targets = session.send('Target.getTargets')['targetInfos']
            count = sum(target.get('type') == 'page' for target in targets)
        finally:
            session.detach()
        if count >= MAX_AUTOMATIC_PAGES:
            raise BrowserPageCapacityError()
        return
    count = 0
    for page in getattr(context, "pages", ()):
        try:
            if page.is_closed():
                continue
        except Exception:
            pass  # 无法读取状态也占额度，不推断它可回收。
        count += 1
    if count >= MAX_AUTOMATIC_PAGES:
        raise BrowserPageCapacityError()


@contextmanager
def page_admission(context):
    # 与媒体工作槽是不同的锁文件；只在检查和创建阶段持有。
    with _creation_lock:
        if getattr(_state, "active", False):
            _check_capacity(context)
            yield
            return
        with file_work_slot("browser-pages.lock"):
            _state.active = True
            try:
                _check_capacity(context)
                yield
            finally:
                _state.active = False


def new_budgeted_page(context):
    with page_admission(context):
        return context.new_page()
