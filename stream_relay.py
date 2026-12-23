"""بث مباشر: رفع أجزاء الملف للبوت وهو لسه بيتحمل (بدون حفظ على الديسك)."""
import asyncio
import inspect
import math
import os
import time

from pyrogram import raw, utils
from pyrogram.enums import ParseMode
from pyrogram.session import Session

MB = 1024 * 1024
PART = 512 * 1024
MIN_SIZE = 10 * MB            # الأصغر من كده يمشي بالطريقة العادية
MAX_PART = 1900 * MB          # الملف الأكبر من كده يتبعت أجزاء
DOWNLOADERS = max(1, min(4, int(os.getenv("STREAM_DL", "3"))))
UPLOADERS = max(1, min(6, int(os.getenv("STREAM_UL", "4"))))
_lock = asyncio.Lock()        # ملف واحد في المرة لحماية الحسابات


def can_stream(msg):
    media = msg.document or msg.video or msg.audio
    return bool(media and MIN_SIZE < (media.file_size or 0))


async def _relay_part(source, bot, msg, chat_id, first, size, name, whole, caption, report):
    """يبث جزء من الملف يبدأ من القطعة first وحجمه size."""
    media = msg.document or msg.video or msg.audio
    chunks = math.ceil(size / MB)
    per = math.ceil(chunks / DOWNLOADERS)
    file_id = bot.rnd_id()
    total_parts = math.ceil(size / PART)
    queue = asyncio.Queue(maxsize=12)     # حوالي 6 ميجا في الذاكرة
    sent = 0

    async def download(start):
        count = min(per, chunks - start)
        index, got = start * 2, 0
        async for chunk in source.stream_media(msg, limit=count, offset=first + start):
            for pos in range(0, len(chunk), PART):
                await queue.put((index, chunk[pos:pos + PART]))
                index += 1
            got += len(chunk)
        # Pyrogram ممكن يوقف التحميل بصمت لو حصل خطأ، فلازم نتأكد
        expected = min(count * MB, size - start * MB)
        if got != expected:
            raise RuntimeError(f"تحميل ناقص: {got} من {expected}")

    async def upload(session):
        nonlocal sent
        while True:
            item = await queue.get()
            if item is None:
                return
            index, data = item
            ok = await session.invoke(raw.functions.upload.SaveBigFilePart(
                file_id=file_id, file_part=index,
                file_total_parts=total_parts, bytes=data))
            if not ok:
                raise RuntimeError("Telegram رفض جزء من الملف")
            sent += len(data)
            await report(len(data))

    if True:
        session = Session(
            bot, await bot.storage.dc_id(), await bot.storage.auth_key(),
            await bot.storage.test_mode(), is_media=True)
        await session.start()
        downloads = [asyncio.create_task(download(s)) for s in range(0, chunks, per)]
        uploads = [asyncio.create_task(upload(session)) for _ in range(UPLOADERS)]

        async def finish():
            await asyncio.gather(*downloads)
            for _ in uploads:
                await queue.put(None)

        tasks = downloads + uploads + [asyncio.create_task(finish())]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await session.stop()

    attributes = [raw.types.DocumentAttributeFilename(file_name=name)]
    if msg.video and whole:
        attributes.append(raw.types.DocumentAttributeVideo(
            duration=msg.video.duration or 0, w=msg.video.width or 0,
            h=msg.video.height or 0, supports_streaming=True))
    if msg.audio and whole:
        attributes.append(raw.types.DocumentAttributeAudio(
            duration=msg.audio.duration or 0, title=msg.audio.title,
            performer=msg.audio.performer))

    await bot.invoke(raw.functions.messages.SendMedia(
        peer=await bot.resolve_peer(chat_id),
        media=raw.types.InputMediaUploadedDocument(
            file=raw.types.InputFileBig(id=file_id, parts=total_parts, name=name),
            mime_type=(whole and media.mime_type) or "application/octet-stream",
            attributes=attributes),
        random_id=bot.rnd_id(),
        **await utils.parse_text_entities(bot, caption, ParseMode.HTML, None)))


async def stream_relay(source, bot, msg, chat_id, progress=None):
    """source: العميل اللي بيقرأ الرسالة، bot: العميل اللي بيرسل."""
    media = msg.document or msg.video or msg.audio
    size = media.file_size
    name = media.file_name or ("video.mp4" if msg.video else "file.bin")
    original = msg.caption.html if msg.caption else ""
    count = math.ceil(size / MAX_PART)
    done = 0

    async def report(amount):
        nonlocal done
        done += amount
        if progress:
            result = progress(done, size)     # الدالة ممكن تكون عادية أو async
            if inspect.isawaitable(result):
                await result

    async with _lock:
        for i in range(count):
            whole = count == 1
            part_name = name if whole else f"{name}.{i + 1:03d}"
            note = original if whole else f"📦 الجزء {i + 1} من {count}"
            await _relay_part(
                source, bot, msg, chat_id, i * (MAX_PART // MB),
                min(MAX_PART, size - i * MAX_PART), part_name, whole, note, report)
        if count > 1 and original:
            await bot.send_message(chat_id, original, parse_mode=ParseMode.HTML)
