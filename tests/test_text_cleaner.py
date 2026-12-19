from koerelay.config import ParserConfig
from koerelay.parser.text_cleaner import (
    clean_message_text,
    extract_archive_va_from_filename,
    extract_hashtags,
    extract_rj_code,
    extract_va_and_circle,
    format_telegram_hashtag,
    infer_common_series_title,
    infer_non_rj_va_candidates,
    is_meaningful_text,
    is_seal_message,
    is_standalone_archive_media,
    is_trailing_summary_line,
    normalize_circle_name,
    split_compound_tag,
    split_multipart_suffix,
)


def test_extract_rj_code_variants() -> None:
    assert extract_rj_code("作品号 RJ01234567 推荐") == "RJ01234567"
    assert extract_rj_code("老编号 rj123456") == "RJ123456"
    assert extract_rj_code("#BJ987654 中文同人") == "BJ987654"
    assert extract_rj_code("VJ12345678 游戏音声") == "VJ12345678"
    assert extract_rj_code("无番号普通标题") is None
    assert extract_rj_code("ARJ123456") is None


def test_is_seal_message() -> None:
    markers = ["#结束", "#end", "#done", "---"]
    assert is_seal_message("#结束", has_media=False, seal_markers=markers) is True
    assert is_seal_message("---", has_media=False, seal_markers=markers) is True
    assert is_seal_message("#RJ123456", has_media=False, seal_markers=markers) is True
    assert is_seal_message("#RJ01234567 #治愈", has_media=False, seal_markers=markers) is True
    # Media messages never act as seal messages
    assert is_seal_message("#结束", has_media=True, seal_markers=markers) is False
    # Multi-line prose with RJ code is a work description, not a standalone seal
    assert is_seal_message("第一行作品名\nRJ123456", has_media=False, seal_markers=markers) is False


def test_extract_hashtags_and_va_circle() -> None:
    markers = ["#结束", "#end", "---"]
    tags = extract_hashtags("新作 #ASMR #治愈 #RJ123456 #结束 #asmr", markers)
    assert tags == ["ASMR", "治愈"]

    # Circle/VA/RJ lines should NOT leak into content hashtags, and #/punctuation on circle/VA are cleaned
    structured = (
        "【新機材導入】えっちな教会懺悔室\n"
        "编号：#RJ320398\n"
        "社团：#Whisp\n"
        "声优：#白沢サヤカ #奏谷しはる\n"
        "[#萌 #ASMR #舔耳]"
    )
    assert extract_hashtags(structured, markers) == ["萌", "ASMR", "舔耳"]
    vas, circle = extract_va_and_circle(structured)
    assert vas == ["白沢サヤカ", "奏谷しはる"]
    assert circle == "Whisp"

    vas2, circle2 = extract_va_and_circle("CV: #そらまめ。\n社团：#シルトクレーテ。")
    assert vas2 == ["そらまめ"]
    assert circle2 == "シルトクレーテ"

    vas3, circle3 = extract_va_and_circle("作品标题\nCV: 佐仓绫音, 悠木碧 / 某声优\n社团：夜樱录音室")
    assert vas3 == ["佐仓绫音", "悠木碧", "某声优"]
    assert circle3 == "夜樱录音室"

    # Scheme-A bulleted archive layout parsing (matches rendered Telegram card)
    style_b = (
        "【新機材導入】えっちな教会懺悔室\n"
        "作品档案\n"
        "· 社团\u3000Whisp\n"
        "· 声优\u3000白沢サヤカ · 奏谷しはる\n"
        "#萌 #ASMR #舔耳\n"
        "RJ320398 · 2021-04-06 · R18"
    )
    vas_b, circle_b = extract_va_and_circle(style_b)
    assert vas_b == ["白沢サヤカ", "奏谷しはる"]
    assert circle_b == "Whisp"
    assert extract_hashtags(style_b, markers) == ["萌", "ASMR", "舔耳"]
    cfg = ParserConfig()
    cleaned_b, title_b = clean_message_text(style_b, cfg.cleanup_regexes, cfg.seal_markers)
    assert "RJ320398 · 2021-04-06 · R18" in cleaned_b
    assert title_b == "【新機材導入】えっちな教会懺悔室"
    # Summary RJ line / archive header before title must never be selected as work title
    _, title_after = clean_message_text(
        "作品档案\n· 发售\u30002021-04-06\n· 分级\u3000R18\nRJ320398 · 2021-04-06 · R18\n真正标题",
        cfg.cleanup_regexes,
        cfg.seal_markers,
    )
    assert title_after == "真正标题"


def test_normalize_circle_and_compound_tags() -> None:
    assert normalize_circle_name("#RG01012045 - 風橙實驗室 HC Lab") == "風橙實驗室 HC Lab"
    assert normalize_circle_name("RG01012045：風橙實驗室") == "風橙實驗室"
    assert split_compound_tag("主题A/主题B") == ["主题A", "主题B"]
    assert split_compound_tag("#主题C/主题D") == ["主题C", "主题D"]
    assert format_telegram_hashtag("Kurihara Risako") == "Kurihara_Risako"

    raw = (
        "标题\n"
        "社团 #RG01012045 - 風橙實驗室 HC Lab\n"
        "声优 #伊橙 #Kurihara_Risako #伊橙/Kurihara Risako\n"
        "#氛围 #主题A/主题B #主题C/主题D"
    )
    vas, circle = extract_va_and_circle(raw)
    assert circle == "風橙實驗室 HC Lab"
    assert vas == ["伊橙", "Kurihara Risako"]
    assert extract_hashtags(raw, ["#结束"]) == ["氛围", "主题A", "主题B", "主题C", "主题D"]


def test_clean_message_text_strips_ads_and_extracts_title() -> None:
    cfg = ParserConfig()
    raw = (
        "【中文】深夜耳语催眠体验 #催眠 #ASMR\n"
        "CV: 某声优\n"
        "解压密码: 123456\n"
        "https://t.me/some_channel\n"
        "@some_admin\n"
        "======"
    )
    cleaned, title = clean_message_text(raw, cfg.cleanup_regexes, cfg.seal_markers)
    assert "解压密码" not in cleaned
    assert "https://t.me/" not in cleaned
    assert "@some_admin" not in cleaned
    assert "深夜耳语催眠体验" in title
    assert "#催眠" not in title


def test_vtuber_header_filename_fallback_and_standalone_detection() -> None:
    cfg = ParserConfig()
    raw = "#羊娘めめ[#掏耳 #有人声]ASMR ☾ 耳かき ¦ 超♡微振動 | 羊娘めめ VTuber"
    vas, circle = extract_va_and_circle(raw)
    assert vas == ["羊娘めめ"]
    assert circle is None
    assert extract_hashtags(raw, cfg.seal_markers) == ["掏耳", "有人声"]
    _, title = clean_message_text(raw, cfg.cleanup_regexes, cfg.seal_markers)
    assert title == "ASMR ☾ 耳かき ¦ 超♡微振動"
    assert is_standalone_archive_media(raw) is True
    assert is_standalone_archive_media("RJ01234567 某个带编号的作品") is False
    assert is_standalone_archive_media("01") is False

    assert extract_archive_va_from_filename("ASMR_耳かき｜羊娘めめ.mp3") == "羊娘めめ"
    assert extract_archive_va_from_filename("睡眠引入 | 鬼花まりす VTuber.mp3") == "鬼花まりす"
    assert extract_archive_va_from_filename("01_KU100|高音质.mp3") is None


def test_multipart_suffix_and_common_series_title() -> None:
    assert split_multipart_suffix("温泉回 Part1") == ("温泉回", True)
    assert split_multipart_suffix("温泉回_P02") == ("温泉回", True)
    assert split_multipart_suffix("深夜杂谈 (2)") == ("深夜杂谈", True)
    assert split_multipart_suffix("晚安录播 上") == ("晚安录播", True)
    assert split_multipart_suffix("普通单集作品") == ("普通单集作品", False)

    assert infer_common_series_title(["温泉回 Part1", "温泉回 Part2", "温泉回 Part3"]) == "温泉回"
    assert infer_common_series_title(["深夜吃播_01", "深夜吃播_02"]) == "深夜吃播"


def test_infer_non_rj_va_candidates() -> None:
    assert infer_non_rj_va_candidates("2026/12/15 08:00\n[#ポメ子]", "2026/12/15 08:00", ["ポメ子"]) == ["ポメ子"]
    assert infer_non_rj_va_candidates("深夜掏耳\n[#掏耳]", "深夜掏耳", ["掏耳"]) == []
    assert infer_non_rj_va_candidates(
        "深夜回\n#鬼花まりす #掏耳",
        "深夜回",
        ["鬼花まりす", "掏耳"],
        known_vas=["鬼花まりす", "利香"],
    ) == ["鬼花まりす"]


def test_va_line_does_not_bleed_into_synopsis_and_preserves_inner_parens() -> None:
    raw = (
        "【中文配音版】机器女仆【星野A】\n"
        "声优\n"
        "简介：在一个荒废的世界里，你孤身一人，继续着寻找“人类幸存者”的旅程。\n"
        "社团：风铃社(WindBell)\n"
        "#星野A #ASMR"
    )
    vas, circle = extract_va_and_circle(raw)
    assert vas == []
    assert circle == "风铃社(WindBell)"
    assert format_telegram_hashtag(circle) == "风铃社_WindBell"

    inline_synopsis = "声优：简介：在一个荒废的世界里，遇到了机器人。"
    vas2, _ = extract_va_and_circle(inline_synopsis)
    assert vas2 == []


def test_hashtag_underscore_unescaping_for_circle_va_and_tags() -> None:
    raw = (
        "中文音声作品\n"
        "编号：#RJ01225916\n"
        "社团：#风铃社_WindBell\n"
        "声优：#星野_A\n"
        "[#甜蜜_纯爱 #示例_标签]"
    )
    vas, circle = extract_va_and_circle(raw)
    assert circle == "风铃社 WindBell"
    assert vas == ["星野 A"]
    assert extract_hashtags(raw, ["#结束"]) == ["甜蜜 纯爱", "示例 标签"]
    assert normalize_circle_name("#B_bishop") == "B bishop"


def test_trailing_summary_and_gratitude_line_ignored_as_title() -> None:
    assert is_trailing_summary_line("136 结束 感谢分享") is True
    assert is_trailing_summary_line("全12话 完结 感谢") is True
    assert is_trailing_summary_line("声优A 夜间音轨45") is False
    _, cleaned_single = clean_message_text("#声优A 136 结束 感谢分享", cleanup_regexes=[], seal_markers=["#结束"])
    assert cleaned_single == ""
    _, cleaned_multi = clean_message_text("声优：#声优A\n136 结束 感谢分享", cleanup_regexes=[], seal_markers=["#结束"])
    assert cleaned_multi == ""
