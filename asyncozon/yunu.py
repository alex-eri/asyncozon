from odata1c import Connection, Manager
from decimal import Decimal

from aiohttp.client import ClientSession
import asyncio
from pprint import pprint
import json

from itertools import groupby
from operator import itemgetter
from .db import get_pool
import asyncpg

import logging

logger = logging.getLogger(__name__)


from datetime import date, timedelta, datetime


def daterange(start_date: date, end_date: date):
    days = int((end_date - start_date).days) + 1
    for n in range(days):
        yield start_date + timedelta(n)


async def process_products(orders, config):

    cabinets = list((c,) for c in set(o["cabinet_id"] for o in orders))

    # pprint(cabinets)

    products = dict()
    for o in orders:
        for p in o["products"]:
            if not products.get(p["id"]):
                products[p["id"]] = set()
            products[p["id"]].add(p["article"].strip())

    products_list = [(k, list(v), config["yunu"]["owner"]) for k, v in products.items()]

    dbpool = await get_pool(config)

    async with dbpool.acquire() as db:
        print(products_list)
        if cabinets:
            r = await db.executemany(
                """--sql
                insert into yunu."cabinets"  (id) values ($1) on conflict(id) do nothing
                """,
                cabinets,
            )

        r = await db.executemany(
            """--sql
                insert into yunu."products" (id, articles, owner) values ($1,$2, $3) on conflict (id) do update set articles = array( select distinct unnest( yunu."products".articles || excluded.articles))
            """,
            products_list,
        )

        r = await db.execute("""--sql

            UPDATE  yunu."products" p set  "Номенклатура_id" = (
                  Select id from catalogs."Номенклатура" n where n.owner = p.owner and regexp_replace(n."Code", '\\s+$', '') = ANY(p.articles) limit 1
                )
            WHERE "Номенклатура_id" is null

            """)


async def process_orders(orders, config, order_date, status):

    orders_list = []
    products_list = []
    for o in orders:
        orders_list.append(
            (
                o["number"],
                o["cabinet_id"],
                o["amount"],
                o["marketplace_number"],
                o["marketplace"],
                o["created_date"],
                o["order_created"],
                status,
                order_date,
            )
        )
        for line_number, p in enumerate(o["products"]):
            products_list.append(
                (
                    o["number"],
                    line_number,
                    p["id"],
                    p["quantity"],
                    p["article"],
                    p["cises"],
                    p["price"],
                )
            )

    dbpool = await get_pool(config)

    async with dbpool.acquire() as db:
        r = await db.executemany(
            """--sql
                insert into yunu."orders" 
                (number, cabinet_id, amount, marketplace_number, marketplace, created_date, order_created, status, "date")
                values 
                ($1,$2,$3,$4,$5,$6::text::timestamptz,$7::text::timestamptz,$8,$9) 
                on conflict (number) do update set 
                (cabinet_id, amount, marketplace_number, marketplace, created_date, order_created, status, "date")
                =
                ($2,$3,$4,$5,$6::text::timestamptz,$7::text::timestamptz,$8,$9) 
            """,
            orders_list,
        )

        r = await db.executemany(
            """--sql
            insert into yunu."order_products" 
            (
                order_id,
                line_number,
                product_id,
                quantity,
                article,
                cises,
                price
            )
            values
            (
                $1,
                $2,
                $3,
                $4,
                $5,
                $6,
                $7
            ) on conflict ( order_id,line_number) do update set 
            (
                order_id,
                line_number,
                product_id,
                quantity,
                article,
                cises,
                price
              )= (
                $1,
                $2,
                $3,
                $4,
                $5,
                $6,
                $7
            )
            """,
            products_list,
        )


async def create1c(config):
    dbpool = await get_pool(config)
    Склад_Key = config["yunu"]["склад1с"]

    async with dbpool.acquire() as db:
        cabinets = dict()
        cabinets_rows = await db.fetch("""--sql
        select id, "Контрагент_RefKey", "Клиент_RefKey", variant, "name" from yunu.cabinets
        """)
        # pprint(cabinets)
        for c in cabinets_rows:
            cabinets[c["id"]] = dict(c)

        orders_rows = await db.fetch(
            """--sql
        
            select o.date, o.cabinet_id,
                o.number as number_unu,
                o.marketplace, o.marketplace_number,
                n."Ref_Key" as "Номенклатура_Key" , op.quantity,  op.price as opprice ,
                st."Стоимость",  coalesce( round(st."Стоимость"*(c."Наценка")), op.price) as price

            from yunu.order_products op
            left join yunu.products p on op.product_id = p.id
            left join catalogs."Номенклатура" n on p."Номенклатура_id" = n.id
            inner join yunu.orders o on o.number = op.order_id
            left join yunu.cabinets c on o.cabinet_id = c.id
            left join (
                select ist.owner, ist."Номенклатура_Key", min(ist."Стоимость") as "Стоимость"  
                from outstocking."СтоимостьТоваров" ist  
                where ist."СкладскаяТерритория_Key" = $1
                group by ist.owner, ist."Номенклатура_Key"
                ) st on n."Ref_Key" = st."Номенклатура_Key" and n.owner = st.owner

            where o."Реализация1С" is null

            order by o.date, o.cabinet_id
        """,
            Склад_Key,
        )

        orders = [dict(o) for o in orders_rows]

        for отгрузка_group, товары_отгрузки in groupby(
            orders, key=lambda o: (o["date"], o["cabinet_id"])
        ):
            print("=" * 20, отгрузка_group, "=" * 20)
            datedoc, cabinet_id = отгрузка_group

            datedoc: date

            cabinet = cabinets[cabinet_id]

            номера_отгрузок_юну = set()
            товары_для_1с = []
            номера_отгрузок_кабинета = set()

            СуммаДокумента = 0
            НДСДокумента = 0

            for n, ot in enumerate(товары_отгрузки):
                номера_отгрузок_юну.add(ot["number_unu"])
                номера_отгрузок_кабинета.add(ot["marketplace_number"])
                Сумма = ot["price"] * ot["quantity"]
                СуммаДокумента += Сумма
                if ot["opprice"] == ot["price"]:
                    Скидка = 0
                else:
                    Скидка = ot["opprice"] * ot["quantity"] - Сумма

                if cabinet["variant"] == "Передача11.0":
                    СтавкаНДС_Key = "127e9870-b16f-11ee-8209-00163e88a74c"
                    СуммаНДС = 0
                elif cabinet["variant"] == "Реализация":
                    СуммаНДС = (Сумма * Decimal(22)) / Decimal(122)
                    НДСДокумента += СуммаНДС
                    СтавкаНДС_Key = "234bc4e4-d53e-11f0-90af-cee641da0f98"
                else:
                    raise Exception("Плохой кабинет")

                товары_для_1с.append(
                    {
                        "LineNumber": n + 1,
                        "Номенклатура_Key": ot["Номенклатура_Key"],
                        "КоличествоУпаковок": ot["quantity"],
                        "Количество": ot["quantity"],
                        "Цена": ot["opprice"],
                        "Сумма": Сумма,
                        "СтавкаНДС_Key": СтавкаНДС_Key,
                        "СуммаНДС": СуммаНДС,
                        "СуммаСНДС": Сумма,
                        "КодСтроки": n + 1,
                        "СуммаРучнойСкидки": Скидка,
                        "СуммаАвтоматическойСкидки": 0,
                        "ПроцентРучнойСкидки": 0,
                        "ПроцентАвтоматическойСкидки": 0,
                        "Склад_Key": Склад_Key,
                        "СтатусУказанияСерий": 0,
                        "СуммаВзаиморасчетов": Сумма,
                        "СуммаБонусныхБалловКСписанию": 0,
                        "СуммаБонусныхБалловКСписаниюВВалюте": 0,
                        "СуммаНачисленныхБонусныхБалловВВалюте": 0,
                        "СуммаНДСРегл": СуммаНДС,
                        "СуммаНДСУпр": СуммаНДС,
                    }
                )

            if cabinets[cabinet_id]["variant"] == "Передача11.0":
                Соглашение = config["yunu"]["Соглашение_Комиссии"]
                ХозяйственнаяОперация = "ПередачаНаКомиссию"
                НалогообложениеНДС = ""
            elif cabinets[cabinet_id]["variant"] == "Реализация":
                Соглашение = config["yunu"]["Соглашение_Реализации"]
                ХозяйственнаяОперация = "РеализацияКлиенту"
                НалогообложениеНДС = "ПродажаОблагаетсяНДС"

            Коментарий = f"Отгрузки: {'; '.join(номера_отгрузок_кабинета)} на маркетплейс [{cabinets[cabinet_id]['name']}]({cabinet_id})\nОтгрузки ЮНУ за {datedoc.isoformat()}:\n{'; '.join(номера_отгрузок_юну)}"

            dt = datetime.combine(datedoc, datetime.min.time())

            Реализация = {
                "DeletionMark": False,
                "Date": dt.isoformat(),
                "Posted": False,
                "Валюта_Key": "22b4c77b-e93a-11e7-9ad9-bc5ff404c632",
                "ВалютаВзаиморасчетов_Key": "22b4c77b-e93a-11e7-9ad9-bc5ff404c632",
                "Организация_Key": config["yunu"]["Организация_Key"],
                "Контрагент_Key": cabinet["Контрагент_RefKey"],
                "Менеджер_Key": "2202af54-e4a6-11eb-349a-7656f1ea1c1c",
                "НалогообложениеНДС": НалогообложениеНДС,
                "СуммаДокумента": СуммаДокумента,
                "Партнер_Key": cabinet["Клиент_RefKey"],
                "Подразделение_Key": config["yunu"]["Подразделение_Key"],
                "СкидкиРассчитаны": True,
                "Склад_Key": config["yunu"]["склад1с"],
                "Согласован": True,
                "Соглашение_Key": Соглашение,
                "СуммаВзаиморасчетов": СуммаДокумента,
                "Комментарий": Коментарий,
                "ХозяйственнаяОперация": ХозяйственнаяОперация,
                "ЦенаВключаетНДС": True,
                "Статус": "Отгружено",
                "СпособДоставки": "Самовывоз",
                "ПорядокРасчетов": "ПоНакладным",
                "ВидыЗапасовУказаныВручную": False,
                "ВариантОформленияПродажи": "РеализацияТоваровУслуг",
                "ЕстьМаркируемаяПродукцияГИСМ": False,
                "ОплатаВВалюте": False,
                # "КодСпециальныхОбстоятельств": "00005",
                "Товары": товары_для_1с,
            }

            async with Connection(**config["базы"][config["yunu"]["owner"]]) as odata:
                # async for real in (
                #     odata.request()
                #     .Document("РеализацияТоваровУслуг")
                #     .filter(f"Number eq '{"5204-025694"}'")
                #     .all()
                # ):
                #     print("=" * 40)
                #     print(json.dumps(real, ensure_ascii=False, indent=2))
                res = (
                    await odata.request()
                    .Document("РеализацияТоваровУслуг")
                    .add(Реализация)
                )

                print("=" * 80)

                if res["Ref_Key"]:
                    pprint(res["Number"])
                else:
                    logger.error("Реализация не сохранилась")
                    continue

                updated = await db.execute(
                    """--sql
                    UPDATE yunu.orders o SET "Реализация1С" = $1 Where o.number = any($2)
                    """,
                    res["Ref_Key"],
                    list(номера_отгрузок_юну),
                )
                print(updated)

                if res["Ref_Key"]:
                    respost = (
                        await odata.request()
                        .Document("РеализацияТоваровУслуг")
                        .post(res["Ref_Key"])
                    )
                else:
                    logger.error("Реализация не сохранилась")
                    continue


async def getyunu(config):
    dbpool = await get_pool(config)

    async with dbpool.acquire() as db:
        start_date = await db.fetchval("""--sql
            SELECT max(o."date") from yunu.orders o WHERE o."Реализация1С" is not null;
        """)

    #start_date = date(2026,11,20)

    dates = daterange(start_date, date.today())

    for order_date in dates:
        async with ClientSession(
            base_url="https://app.yunu.ru/api/v2.0/",
            headers={
                "Authorization": f"Bearer {config['yunu']['TOKEN']}",
                "Content-Type": "application/json",
            },
        ) as client:

            async with client.post(
                "orders/shipped", json={"date": order_date.isoformat()}
            ) as r:
                shipped = await r.json()
                # pprint(shipped)
            orders = shipped["result"]["orders"]
            await process_products(orders, config)
            await process_orders(orders, config, order_date, "shipped")


def cis_to_1c(cis):
    assert cis[0:2] == "01", "Не код экземпляра"
    assert cis[16:18] == "21", "Нет серийника"
    return f"({cis[0:2]}){cis[2:16]}({cis[16:18]}){cis[18:]}"


async def setmarks(config):
    dbpool = await get_pool(config)
    cises_rows: list[asyncpg.Record]
    async with dbpool.acquire() as db, Connection(
        **config["базы"][config["yunu"]["owner"]]
    ) as odata:
        cises_rows = await db.fetch("""--sql
            select Н."Ref_Key" as "Номенклатура_RefKey" , cis as "ШК", "Реализация1С", op.order_id as orders from yunu.order_products op
            inner join lateral unnest(op.cises) AS cis ON true
            join yunu.orders o on op.order_id = o.number
            join yunu.products p on op.product_id = p.id
            join catalogs."Номенклатура" Н on p."Номенклатура_id" = Н.id
            where not marked1c 
            order by "Реализация1С"
        """)

        cises_rows.sort(lambda x: x["Реализация1С"])

        for real_key, real_group in groupby(cises_rows, lambda x: x["Реализация1С"]):
            ШКУпаковок = []
            for ln, line in enumerate(real_group, 1):
                ШК = await anext(
                    odata.request()
                    .Catalog("ШтрихкодыУпаковокТоваров")
                    .filter(f"ЗначениеШтрихкода eq '{cis_to_1c(line['cis'])}'")
                    .all()
                )
                pprint(ШК)
                if not (ШК.get("Ref_Key")):
                    ШК = await odata.request().Catalog("ШтрихкодыУпаковокТоваров").add(
                        {
                            "ЗначениеШтрихкода": cis_to_1c(line["cis"]),
                            "КоличествоПотребительскихУпаковок": 1,
                            "ТипУпаковки": "МаркированныйТовар",
                            "ТипШтрихкода": "GS1_DataMatrix",
                            "Количество": 1,
                            "Номенклатура_Key": line["Номенклатура_RefKey"],
                            "Упаковка_Key": "00000000-0000-0000-0000-000000000000",

                        }
                    )
                    pprint(ШК)
                if not (ШК.get("Ref_Key")):
                    raise Exception('ШтрихкодыУпаковокТоваров не создался')
                
                ШКУпаковок.append(
                    {"LineNumber": f"{ln}", "ШтрихкодУпаковки_Key": ШК["Ref_Key"]}
                )

            retreal = (
                await odata.request()
                .Document("РеализацияТоваровУслуг")
                .patch(real_key, {"ШтрихкодыУпаковок": ШКУпаковок})
            )
            pprint(retreal)


async def main(config):
    await getyunu(config)
    #await create1c(config)
    # await setmarks(config)


if __name__ == "__main__":

    config = {
        "pg": "postgresql://postgres:postgres@192.168.0.43:5432/marketplacetools",
        "yunu": {
            "owner": "2bb333ea-edeb-4f77-913f-f2770ecd0b87",
            "склад1с": "3384ec4a-e718-11f1-8c78-00163e88a74c",
            "TOKEN": "b771f5aaac7e23ae960ed18a5fad3cbc",
            "Организация_Key": "f2c47e61-e93a-11e7-9ad9-bc5ff404c632",
            "Соглашение_Комиссии": "722962a8-f321-11ed-9c84-7656f1ea1c1c",
            "Соглашение_Реализации": "7f5ecf16-f9fe-11f1-8c07-00163e88a74c",
            "Подразделение_Key": "5b5d8626-8884-11f0-85ca-06bf6492a31d",
        },
        "базы": {
            "2bb333ea-edeb-4f77-913f-f2770ecd0b87": {
                "base_url": "http://1c.ins37.ru/IS",
                "username": "odata.user",
                "password": "zdflOri2PXuJiGKzaPbBMzBimQuP38Bz",
            },
            "a66c4be8-b813-4115-9aad-4e4717cd7134": {
                "base_url": "http://1c.ins37.ru/CS",
                "username": "odata.user",
                "password": "zdflOri2PXuJiGKzaPbBMzBimQuP38Bz",
            },
            "f4fb3e16-2e71-43cc-80e5-1c50f6a8adaf": {
                "base_url": "http://1c.ins37.ru/Akvatoria",
                "username": "odata.user",
                "password": "zdflOri2PXuJiGKzaPbBMzBimQuP38Bz",
            },
        },
    }

    asyncio.run(main(config))


# https://app.yunu.ru/api/v1.0/product/list?page=1&perPage=100


def guid_to_1c_hex(guid_str: str) -> str:
    # Убираем дефисы и приводим к нижнему регистру (или верхнему для SQL)
    clean = guid_str.replace("-", "").lower()
    if len(clean) != 32:
        raise ValueError("Некорректный формат GUID")
    idrref = clean[16:20] + clean[20:32] + clean[12:16] + clean[8:12] + clean[0:8]
    return f"{idrref}"


def refhex_to_giud(idrref: str) -> str:
    clean = idrref.strip().lower()
    if clean.startswith("0x"):
        clean = clean[2:]
    if len(clean) != 32:
        raise ValueError("Некорректный формат IDRREF")

    p1 = clean[24:32]
    p2 = clean[20:24]
    p3 = clean[16:20]
    p4 = clean[0:4]
    p5 = clean[4:16]

    return f"{p1}-{p2}-{p3}-{p4}-{p5}"
