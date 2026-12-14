"""随机掉落只使用配置、名称和图标完整的正式装备。"""

from functools import lru_cache

from config import Config
from utils.res_loader import res


def _property_max_level(groups):
    """属性组覆盖的最高等级；无有效组返回 0。"""
    return max((g.get("max_level", 0) for g in groups or ()), default=0)


@lru_cache(maxsize=1)
def random_equipment_ids():
    """返回可随机掉落的装备ID；UI.icon中的目录占位不代表有可用图标。"""
    weapons = {
        row["item_i_d"]
        for row in res["Weapon"]["weapon"]["datas"]
        if row.get("item_i_d") and row.get("new_weapon_system_type") in (1, 2, 3, 4, 5)
    }
    armors = {row["item_i_d"] for row in res["Armor"]["armor"]["datas"]}
    icons = {row["i_d"]: row for row in res["UI"]["icon"]["datas"]}
    texts = {
        row["i_d"]: row for row in res["String_Simplified"]["string_item_text"]["datas"]
    }
    # 随机掉落按等级生成装备属性(_property_group_index 按等级查组，
    # 等级超出覆盖区间会抛 ValueError)：只保留属性覆盖到最高可掉等级
    # （世界等级表 monster_level 最大值）的装备，如仅覆盖 1 级的基础
    # 武器（1101100 等）不进入随机池。
    max_drop_level = max(
        (r.get("monster_level", 0) for r in res["Level"]["world_level"]["datas"]),
        default=0,
    )
    weapon_rows = {
        row["item_i_d"]: row
        for row in res["Weapon"]["weapon"]["datas"]
        if row.get("item_i_d")
    }
    armor_rows = {row["i_d"]: row for row in res["Armor"]["armor"]["datas"]}
    weapon_prop_max = {
        row["i_d"]: _property_max_level(row.get("weapon_property_group_info"))
        for row in res["Weapon"]["weapon_property"]["datas"]
    }
    armor_prop_max = {
        row["i_d"]: _property_max_level(row.get("armor_property_group_info"))
        for row in res["Armor"]["armor_property"]["datas"]
    }
    eligible = set()
    for row in res["Item"]["item"]["datas"]:
        item_id = row["i_d"]
        tag = row.get("new_bag_item_tag")
        if tag == 2:
            if item_id not in weapons:
                continue
            wrow = weapon_rows.get(item_id)
            if (
                not wrow
                or weapon_prop_max.get(wrow.get("weapon_property_i_d"), 0)
                < max_drop_level
            ):
                continue
        elif tag == 3:
            if item_id not in armors:
                continue
            arow = armor_rows.get(item_id)
            if (
                not arow
                or armor_prop_max.get(arow.get("armor_property_i_d"), 0)
                < max_drop_level
            ):
                continue
        else:
            continue
        icon = icons.get(row.get("icon_i_d"))
        paths = icon.get("asset_full_name") if icon else None
        if not isinstance(paths, (list, tuple)) or not paths:
            continue
        if not all(
            isinstance(path, str)
            and path.strip()
            and not path.strip().endswith(("/", "\\"))
            for path in paths
        ):
            continue
        text = texts.get(row.get("text_i_d"))
        labels = text.get("text") if text else None
        if not isinstance(labels, (list, tuple)) or not labels:
            continue
        name = labels[0]
        if not isinstance(name, str) or not name.strip():
            continue
        if (
            name.strip()
            .casefold()
            .startswith(Config.RANDOM_EQUIPMENT_TEST_NAME_PREFIXES)
        ):
            continue
        eligible.add(item_id)
    return frozenset(eligible)
