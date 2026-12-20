import telebot
from dotenv import load_dotenv
import re
from decimal import Decimal
from datetime import datetime
from zoneinfo import ZoneInfo
from telebot.types import (ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove,
                           InlineKeyboardMarkup,
                           InlineKeyboardButton)
import os

from config import BOT_TOKEN, ADMIN_ID
from database import (init_db, ensure_admin, register_user, get_user_by_telegram_id, add_income, get_user_total_income)
from database import migrate_income_service_constraint
from database import get_user_income_periods
from datetime import timedelta
from io import BytesIO
from threading import Lock

from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg

from database import get_income_statistics, get_income_history


load_dotenv()

if not BOT_TOKEN:
    print("Не найден BOT_TOKEN")

bot = telebot.TeleBot(BOT_TOKEN)

MOSCOW_TZ = ZoneInfo("Europe/Moscow")

pending_income_amounts = {}
pending_income_dates = {}

def parse_amount(amount_text):
    normalized = (
        amount_text.strip()
        .replace(" ", "")
        .replace("\u00a0", "")
        .replace(",", ".")
    )

    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", normalized):
        raise ValueError(
            "Введи корректную сумму. Например: 1500 или 1500,50"
        )

    amount = Decimal(normalized)

    if amount <= 0:
        raise ValueError("Сумма должна быть больше нуля.")

    return int(amount * 100)

def main_menu():
    markup = ReplyKeyboardMarkup(resize_keyboard=True)
    markup.row(KeyboardButton("💵 Добавить доход"), KeyboardButton("📊 Статистика"))
    markup.row(KeyboardButton("🗓️ Доходы за период"), KeyboardButton("📋 История доходов"))

    return markup

@bot.message_handler(func=lambda message: message.text == "💵 Добавить доход")
def add_income_start(message):

    prompt = bot.send_message(
        message.chat.id,
        "💰 Введите сумму дохода в рублях:\n"
        "Для отмены напишите: Отмена"
    )

    bot.register_next_step_handler(
        prompt,
        process_income_amount
    )


def process_income_amount(message):

    if cancel_income(message):
        bot.send_message(
            message.chat.id,
            "Добавление дохода отменено.",
            reply_markup=main_menu()
        )
        return

    try:
        amount_kopecks = parse_amount(message.text or "")
    except ValueError as error:
        prompt = bot.send_message(
            message.chat.id,
            f"⚠️ {error}\nПопробуй ещё раз."
        )
        bot.register_next_step_handler(prompt, process_income_amount)
        return

    pending_income_amounts[message.from_user.id] = amount_kopecks

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(
        "Пропустить",
        callback_data="skip_income_service"
    ))

    prompt = bot.send_message(
        message.chat.id,
        "📝 Моежете указать источник дохода или описание услуги.\n\n"
        "Например: Маникюр.\n\n"
        "Если не хотите указывать источник дохода:\n"
        "Можете нажать кнопку Пропустить.",
        reply_markup=markup
    )

    bot.register_next_step_handler(
        prompt,
        process_income_service,
        amount_kopecks
    )

def cancel_income(message):
    return (message.text or "").strip().lower() in (
        "отмена",
        "❌ отмена"
    )

def save_income_and_finish(chat_id, telegram_id, amount_kopecks, service, created_at):

    user = get_user_by_telegram_id(telegram_id)

    if not user or user["status"] != "active":
        bot.send_message(chat_id, "Нет доступа.")
        return

    try:
        add_income(
            user_id=user["id"],
            amount=amount_kopecks,
            service=service,
            created_at=created_at
        )

    except Exception as error:
        print(f"Ошибка сохранения дохода: {error}")
        bot.send_message(
            chat_id,
            "Не удалось сохранить доход.",
            reply_markup=main_menu()
        )
        return

    rubles, kopecks = divmod(amount_kopecks, 100)
    saved_date = datetime.fromisoformat(created_at)

    bot.send_message(
        chat_id,
        "✅ Ваш доход сохранён!\n\n"
        f"💰 Сумма: {rubles:,}".replace(",", " ")
        + f",{kopecks:02d} ₽\n"
        f"📝 Источник дохода: {service or 'Без комментария'}\n"
        f"🗓️ дата: {saved_date.strftime('%d.%m.%Y')}",
        reply_markup=main_menu()
    )

def request_income_date(chat_id, telegram_id, amount_kopecks, service):

    current_time = datetime.now(MOSCOW_TZ)

    pending_income_dates[telegram_id] = {
        "amount": amount_kopecks,
        "service": service,
        "current_time": current_time
    }

    markup = InlineKeyboardMarkup(row_width=2)

    markup.add(
        InlineKeyboardButton(
            "Да",
            callback_data="income_date_confirm"
        ),
        InlineKeyboardButton(
            "Изменить",
            callback_data="income_date_change"
        )
    )

    bot.send_message(
        chat_id,
        "Дата получения дохода:\n\n"
        f"{current_time.strftime('%d.%m.%Y')}\n\n"
        "Сохранить эту дату или изменить?",
        reply_markup=markup
    )


@bot.callback_query_handler(
    func=lambda call: call.data == "income_date_confirm"
)
def confirm_income_date(call):

    bot.answer_callback_query(call.id)

    telegram_id = call.from_user.id

    data = pending_income_dates.pop(telegram_id, None)

    if data is None:
        bot.send_message(
            call.message.chat.id,
            "Операция не найдена. Начни добавление дохода заново."
        )
        return

    user = get_user_by_telegram_id(telegram_id)

    if not user or user["status"] != "active":
        bot.send_message(call.message.chat.id, "Нет доступа.")
        return

    bot.edit_message_reply_markup(
        call.message.chat.id,
        call.message.message_id,
        reply_markup=None
    )

    created_at = data["current_time"].isoformat(timespec="seconds")

    save_income_and_finish(
        call.message.chat.id,
        telegram_id,
        data["amount"],
        data["service"],
        created_at
    )


@bot.callback_query_handler(
    func=lambda call: call.data == "income_date_change"
)
def change_income_date(call):

    bot.answer_callback_query(call.id)

    telegram_id = call.from_user.id

    if telegram_id not in pending_income_dates:
        bot.send_message(
            call.message.chat.id,
            "Операция не найдена. Начните добавление дохода заново."
        )
        return

    bot.edit_message_reply_markup(
        call.message.chat.id,
        call.message.message_id,
        reply_markup=None
    )

    prompt = bot.send_message(
        call.message.chat.id,
        "🗓️ Введи дату получения дохода в формате ДД.ММ.ГГГГ.\n\n"
        "Для отмены напишите: Отмена"
    )

    bot.register_next_step_handler(
        prompt,
        process_manual_income_date
    )


def process_manual_income_date(message):

    telegram_id = message.from_user.id

    data = pending_income_dates.get(telegram_id)

    if data is None:
        bot.send_message(
            message.chat.id,
            "Операция не найдена. Начни добавление дохода заново.",
            reply_markup=main_menu()
        )
        return

    if cancel_income(message):
        pending_income_dates.pop(telegram_id, None)

        bot.send_message(
            message.chat.id,
            "Добавление дохода отменено.",
            reply_markup=main_menu()
        )
        return

    date_text = (message.text or "").strip()

    if not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", date_text):
        prompt = bot.send_message(
            message.chat.id,
            "⚠️ Неверный формат даты.\n"
            "Введи дату строго в формате ДД.ММ.ГГГГ.\n"
            "Например: 08.11.2026"
        )

        bot.register_next_step_handler(
            prompt,
            process_manual_income_date
        )
        return

    try:
        selected_date = datetime.strptime(
            date_text,
            "%d.%m.%Y"
        ).date()

    except ValueError:
        prompt = bot.send_message(
            message.chat.id,
            "⚠️ Такой даты не существует. Попробуйте ещё раз."
        )

        bot.register_next_step_handler(
            prompt,
            process_manual_income_date
        )
        return

    saved_datetime = data["current_time"].replace(
        year=selected_date.year,
        month=selected_date.month,
        day=selected_date.day
    )

    created_at = saved_datetime.isoformat(timespec="seconds")

    pending_income_dates.pop(telegram_id, None)

    save_income_and_finish(message.chat.id, telegram_id, data["amount"], data["service"], created_at)

def process_income_service(message, amount_kopecks):

    telegram_id = message.from_user.id

    if cancel_income(message):
        pending_income_amounts.pop(telegram_id, None)
        bot.send_message(
            message.chat.id,
            "Добавление дохода отменено.",
            reply_markup=main_menu()
        )
        return

    service = (message.text or "").strip()

    pending_income_amounts.pop(telegram_id, None)

    request_income_date(
        message.chat.id,
        telegram_id,
        amount_kopecks,
        service
    )


@bot.callback_query_handler(
    func=lambda call: call.data == "skip_income_service"
)
def skip_income_service(call):

    bot.answer_callback_query(call.id)

    telegram_id = call.from_user.id

    amount_kopecks = pending_income_amounts.pop(
        telegram_id,
        None
    )

    if amount_kopecks is None:
        bot.send_message(
            call.message.chat.id,
            "Операция не найдена."
        )
        return

    bot.clear_step_handler_by_chat_id(call.message.chat.id)

    bot.edit_message_reply_markup(
        call.message.chat.id,
        call.message.message_id,
        reply_markup=None
    )

    request_income_date(
        call.message.chat.id,
        telegram_id,
        amount_kopecks,
        ""
    )


INCOME_MONTH_NAMES = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)


def format_income_period(period):
    if len(period) == 7:
        year, month = period.split("-")
        return f"{INCOME_MONTH_NAMES[int(month) - 1]} {year}"

    year, month, day = period.split("-")
    return f"{day}.{month}.{year}"


@bot.message_handler(func=lambda message: message.text == "🗓️ Доходы за период")
def show_income_period_menu(message):
    user = get_user_by_telegram_id(message.from_user.id)
    if not user or user["status"] != "active":
        bot.send_message(message.chat.id, "Нет доступа.")
        return

    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton("Суммарный доход", callback_data="income_report:total"),
        InlineKeyboardButton("Доход за месяц", callback_data="income_report:months"),
        InlineKeyboardButton(
            "Доход за конкретный день", callback_data="income_report:day_months"
        ),
    )
    bot.send_message(message.chat.id, "Какой доход показать?", reply_markup=markup)


@bot.callback_query_handler(
    func=lambda call: bool(call.data) and call.data.startswith("income_report:")
)
def handle_income_report(call):
    user = get_user_by_telegram_id(call.from_user.id)
    if not user or user["status"] != "active":
        bot.answer_callback_query(call.id, "Нет доступа.", show_alert=True)
        return

    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    action, _, period = call.data.removeprefix("income_report:").partition(":")
    user_id = user["id"]

    if action in ("months", "day_months", "days"):
        if action == "days" and not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", period):
            return

        periods = get_user_income_periods(user_id, period if action == "days" else "")
        if not periods:
            bot.send_message(chat_id, "За этот период записей о доходах пока нет.")
            return

        if action == "days":
            prompt = f"Выберите день · {format_income_period(period)}"
            next_action = "day"
        else:
            prompt = "Выберите месяц"
            next_action = "month" if action == "months" else "days"

        for start in range(0, len(periods), 48):
            markup = InlineKeyboardMarkup(row_width=3 if action == "days" else 2)
            buttons = [
                InlineKeyboardButton(
                    format_income_period(value),
                    callback_data=f"income_report:{next_action}:{value}",
                )
                for value in periods[start:start + 48]
            ]
            markup.add(*buttons)
            bot.send_message(chat_id, prompt, reply_markup=markup)
        return

    if action == "total":
        title = "Суммарный доход за всё время"
        period = ""
    elif action == "month" and re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", period):
        title = f"Доход за месяц · {format_income_period(period)}"
    elif action == "day" and re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])-\d{2}", period):
        title = f"Доход за {format_income_period(period)}"
    else:
        return

    total = get_user_total_income(user_id, period)
    rubles, kopecks = divmod(total, 100)
    formatted_rubles = f"{rubles:,}".replace(",", " ")
    bot.send_message(chat_id, f"💰 {title}\n{formatted_rubles},{kopecks:02d} ₽")

@bot.message_handler(func=lambda message: message.text == "📊 Статистика")
def show_statistics(message):

    user = get_user_by_telegram_id(message.from_user.id)

    if not user or user["status"] != "active":
        bot.send_message(message.chat.id, "Нет доступа.")
        return

    if message.chat.type != "private":
        bot.send_message(message.chat.id, "Открой личный чат с ботом.")
        return

    markup = InlineKeyboardMarkup(row_width=1)

    markup.add(
        InlineKeyboardButton(
            "📅 За неделю",
            callback_data="stats_week"
        ),
        InlineKeyboardButton(
            "🛢️ За месяц",
            callback_data="stats_month"
        ),
        InlineKeyboardButton(
            "📊 За год",
            callback_data="stats_year"
        )
    )

    bot.send_message(
        message.chat.id,
        "📊 Статистика доходов\n\n"
        "Выберите интересующий вас период:",
        reply_markup=markup
    )

chart_lock = Lock()


def format_money(amount):
    rubles, kopecks = divmod(amount, 100)

    return (
        f"{rubles:,}".replace(",", " ")
        + f",{kopecks:02d} ₽"
    )


def create_income_chart(labels, amounts, title, interval):

    with chart_lock:

        fig = Figure(figsize=(11, 6), dpi=140)
        canvas = FigureCanvasAgg(fig)

        fig.patch.set_facecolor("#101C30")

        ax = fig.add_axes([0.13, 0.15, 0.83, 0.49])
        ax.set_facecolor("#101C30")

        maximum = max(amounts)
        total = sum(amounts)

        # Переводим копейки в рубли
        values = [amount / 100 for amount in amounts]

        colors = [
            "#60EDC0" if amount == maximum else "#629AFB"
            for amount in amounts
        ]

        bars = ax.bar(
            range(len(labels)),
            values,
            color=colors,
            width=0.65,
            zorder=3
        )

        # Заголовок
        fig.text(
            0.05, 0.91,
            title,
            fontsize=21,
            color="white",
            fontweight="bold"
        )

        # Даты периода
        fig.text(
            0.95, 0.91,
            interval,
            fontsize=14,
            color="#ADC1D9",
            ha="right"
        )

        # Общая сумма
        fig.text(
            0.05, 0.81,
            "Общий доход",
            fontsize=14,
            color="#ADC1D9"
        )

        fig.text(
            0.05, 0.72,
            format_money(total),
            fontsize=24,
            color="white",
            fontweight="bold"
        )

        # Максимальный доход
        fig.text(
            0.95, 0.81,
            "Максимальный доход",
            fontsize=14,
            color="#ADC1D9",
            ha="right"
        )

        fig.text(
            0.95, 0.72,
            format_money(maximum),
            fontsize=20,
            color="#60EDC0",
            fontweight="bold",
            ha="right"
        )

        # Подписи дат
        if len(labels) > 12:
            positions = [0, 5, 10, 15, 20, 25, 29]
        else:
            positions = list(range(len(labels)))

        ax.set_xticks(positions)
        ax.set_xticklabels(
            [labels[i] for i in positions],
            fontsize=11
        )

        ax.tick_params(
            axis="both",
            colors="#ADC1D9",
            length=0,
            pad=10
        )

        ax.set_ylabel(
            "Доход, ₽",
            color="#ADC1D9",
            fontsize=12
        )

        ax.set_ylim(0, max(values) * 1.25)

        # Горизонтальная сетка
        ax.grid(
            axis="y",
            color="#2A3C56",
            linewidth=1
        )

        # Убираем рамки
        for spine in ax.spines.values():
            spine.set_visible(False)

        # Подписываем суммы над столбцами недели
        if len(labels) == 7:

            for bar, amount in zip(bars, amounts):

                ax.annotate(
                    format_money(amount).removesuffix(" ₽")
                    .removesuffix(",00"),
                    (
                        bar.get_x() + bar.get_width() / 2,
                        bar.get_height()
                    ),
                    xytext=(0, 5),
                    textcoords="offset points",
                    ha="center",
                    color="white",
                    fontsize=10,
                    fontweight="bold"
                )

        # Сохраняем график в оперативную память
        image = BytesIO()
        image.name = "statistics.png"

        canvas.print_png(image)
        image.seek(0)

        fig.clear()

        return image

@bot.callback_query_handler(
    func=lambda call: call.data in (
        "stats_week",
        "stats_month",
        "stats_year"
    )
)
def handle_statistics(call):

    user = get_user_by_telegram_id(call.from_user.id)

    if (
        not user
        or user["status"] != "active"
        or call.message.chat.type != "private"
    ):
        bot.answer_callback_query(
            call.id,
            "Нет доступа.",
            show_alert=True
        )
        return

    bot.answer_callback_query(call.id)

    chat_id = call.message.chat.id

    today = datetime.now(MOSCOW_TZ).date()
    end_date = today + timedelta(days=1)

    # Статистика за неделю
    if call.data == "stats_week":

        title = "Доход за неделю"

        start_date = today - timedelta(days=6)

        dates = [
            start_date + timedelta(days=i)
            for i in range(7)
        ]

        labels = [
            day.strftime("%d.%m")
            for day in dates
        ]

        keys = [
            day.strftime("%Y-%m-%d")
            for day in dates
        ]

        by_month = False

    # Статистика за месяц
    elif call.data == "stats_month":

        title = "Доход за месяц"

        start_date = today - timedelta(days=29)

        dates = [
            start_date + timedelta(days=i)
            for i in range(30)
        ]

        labels = [
            day.strftime("%d.%m")
            for day in dates
        ]

        keys = [
            day.strftime("%Y-%m-%d")
            for day in dates
        ]

        by_month = False

    else:

        title = "Доход за год"

        month_names = [
            "Янв", "Фев", "Мар", "Апр",
            "Май", "Июн", "Июл", "Авг",
            "Сен", "Окт", "Ноя", "Дек"
        ]

        dates = []

        for i in range(11, -1, -1):

            year, month = divmod(
                today.year * 12 + today.month - 1 - i,
                12
            )

            dates.append(
                today.replace(
                    year=year,
                    month=month + 1,
                    day=1
                )
            )

        start_date = dates[0]

        labels = [
            month_names[day.month - 1]
            for day in dates
        ]

        keys = [
            day.strftime("%Y-%m")
            for day in dates
        ]

        by_month = True

    # Получаем данные из базы
    statistics = get_income_statistics(
        user["id"],
        start_date,
        end_date,
        by_month
    )

    # Если в определённый день дохода нет, ставим ноль
    amounts = [
        statistics.get(key, 0)
        for key in keys
    ]

    if not any(amounts):

        bot.send_message(
            chat_id,
            "За выбранный период доходов пока нет😪"
        )
        return

    interval = (
        f"{start_date.strftime('%d.%m.%Y')} — "
        f"{today.strftime('%d.%m.%Y')}"
    )

    image = create_income_chart(
        labels,
        amounts,
        title,
        interval
    )

    total = sum(amounts)
    maximum = max(amounts)

    best_period = labels[amounts.index(maximum)]

    with image:

        bot.send_photo(
            chat_id,
            image,
            caption=(
                f"📊 {title}\n\n"
                f"📅 {interval}\n\n"
                f"💰 Общий доход: {format_money(total)}\n"
                f"🏆 Максимум: {format_money(maximum)}\n"
                f"💎 Лучший период: {best_period}"
            )
        )

def create_history_page(user_id, page=0):

    incomes = get_income_history(user_id)

    if not incomes:
        return "История доходов пока пуста😪", None

    pages = []
    current_page = ""
    count = 0

    for income in incomes:

        income_date = datetime.fromisoformat(
            income["created_at"]
        ).strftime("%d.%m.%Y")

        amount = format_money(income["amount"])

        service = income["service"] or "Без описания"

        record = (
            f"📅 {income_date}\n"
            f"💰 {amount}\n"
            f"📝 {service}\n"
            f"_______________\n\n"
        )

        # Учитываем ограничение длины сообщений Telegram
        if current_page and (
            count >= 8
            or len((current_page + record).encode("utf-16-le")) > 7500
        ):
            pages.append(current_page)
            current_page = ""
            count = 0

        while len(record.encode("utf-16-le")) > 7500:
            pages.append(record[:1800])
            record = "📝 Продолжение:\n" + record[1800:]

        current_page += record
        count += 1

    if current_page:
        pages.append(current_page)

    total_pages = len(pages)

    page = max(0, min(page, total_pages - 1))

    text = (
        "📋 История доходов\n\n"
        f"Всего записей: {len(incomes)}\n"
        f"Страница: {page + 1} из {total_pages}\n\n"
        + pages[page]
    )

    markup = InlineKeyboardMarkup(row_width=2)

    buttons = []

    if page > 0:
        buttons.append(
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data=f"history:{page - 1}"
            )
        )

    if page < total_pages - 1:
        buttons.append(
            InlineKeyboardButton(
                "Вперёд ➡️",
                callback_data=f"history:{page + 1}"
            )
        )

    if buttons:
        markup.add(*buttons)
    else:
        markup = None

    return text, markup

@bot.message_handler(
    func=lambda message: message.text == "📋 История доходов"
)
def show_income_history(message):

    user = get_user_by_telegram_id(message.from_user.id)

    if not user or user["status"] != "active":
        bot.send_message(message.chat.id, "Нет доступа.")
        return

    if message.chat.type != "private":
        bot.send_message(message.chat.id, "Открой личный чат с ботом.")
        return

    text, markup = create_history_page(user["id"])

    bot.send_message(
        message.chat.id,
        text,
        reply_markup=markup,
        disable_web_page_preview=True
    )


@bot.callback_query_handler(
    func=lambda call: bool(call.data)
    and call.data.startswith("history:")
)
def handle_history_page(call):

    user = get_user_by_telegram_id(call.from_user.id)

    if (
        not user
        or user["status"] != "active"
        or call.message.chat.type != "private"
    ):
        bot.answer_callback_query(
            call.id,
            "Нет доступа.",
            show_alert=True
        )
        return

    bot.answer_callback_query(call.id)

    page_text = call.data.split(":")[1]

    if not page_text.isdigit():
        return

    page = int(page_text)

    text, markup = create_history_page(
        user["id"],
        page
    )

    if text != call.message.text:

        bot.edit_message_text(
            text=text,
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            reply_markup=markup,
            disable_web_page_preview=True
        )

@bot.message_handler(commands=["start"])
def start(message):
    telegram_id = message.from_user.id

    user, created = register_user(
        telegram_id=telegram_id,
        first_name=message.from_user.first_name,
        username=message.from_user.username,
    )

    if created and telegram_id != ADMIN_ID:
        username = (
            f"@{message.from_user.username}"
            if message.from_user.username
            else "Не указан"
        )

        try:
            bot.send_message(
                ADMIN_ID,
                "🆕 Новый пользователь зарегистрировался!\n\n"
                f"Имя: {message.from_user.first_name}\n"
                f"Username: {username}\n"
                f"Telegram ID: {telegram_id}",
            )
        except Exception as error:
            print(f"Не удалось уведомить администратора: {error}")

    if user["status"] == "active":
        bot.send_message(
            message.chat.id,
            "Привет! Это бот для учёта доходов 💵\n"
            "выберите действие в меню:",
            reply_markup=main_menu(),
        )

if __name__ == "__main__":
    init_db()
    ensure_admin(ADMIN_ID)
    migrate_income_service_constraint()

    print("Бот запущен!")

    bot.infinity_polling()