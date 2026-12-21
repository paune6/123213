# ============================================

async def main():

    logging.basicConfig(
        level=logging.INFO
    )

    try:

        me = await bot.get_me()

        await bot.set_my_commands([
            BotCommand(
                command="start",
                description="Главное меню"
            ),
            BotCommand(
                command="contest_setup",
                description="Задать пост конкурса (админ)"
            ),
            BotCommand(
                command="contest_send",
                description="Разослать пост конкурса (админ)"
            )
        ])

        print()
        print("====================================")
        print("           MILLER STARS")
        print("====================================")
        print(f" Бот: @{me.username}")
        print(f" Администратор: {ADMIN_ID}")
        print(f" Premium эмодзи: {len(EMOJIS)}")
        print(" База данных: подключена")
        print(" Оплата: перевод на Сбер")
        print(f" Реквизиты: {SBER_PHONE}")
        print(f" Звёзды: покупка {money(STAR_COST)} / продажа {money(STAR_PRICE)}")
        print(" Бот запущен!")
        print("====================================")
        print()

        await dp.start_polling(bot)

    finally:

        db.close()

        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
