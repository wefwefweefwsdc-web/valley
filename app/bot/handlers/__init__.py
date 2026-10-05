from aiogram import Router

from app.bot.handlers import admin, membership, menu, setup, start


def build_router() -> Router:
    router = Router(name="root")
    # admin and setup before menu: menu ends with a catch-all message handler
    router.include_routers(admin.router, setup.router, start.router, membership.router, menu.router)
    return router
