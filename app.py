import datetime
import hmac
import io
import json
import os
import re
import tempfile
import traceback
import wave
from zoneinfo import ZoneInfo


import streamlit as st
from google import genai
from google.genai import types




# 使用するGeminiモデルの既定値（Secretsの GEMINI_MODEL で上書き可能）
DEFAULT_MODEL = "gemini-2.5-flash"


# プルダウンで選べるモデル一覧（表示名: モデルID）
MODEL_OPTIONS = {
    "Gemini 2.5 Flash（標準・おすすめ）": "gemini-2.5-flash",
    "Gemini 2.5 Flash-Lite（高速・回数重視）": "gemini-2.5-flash-lite",
    "Gemini 2.5 Pro（高精度・専門用語向け）": "gemini-2.5-pro",
    "Gemini 3.5 Flash-Lite（従来モデル）": "gemini-3.5-flash-lite",
    "その他（モデルIDを直接入力）": "custom",
}


# サーバーはUTC（日本時間より9時間遅れ）で動くため、日付は日本時間で取得する
JST = ZoneInfo("Asia/Tokyo")




def today_jst() -> str:
    """日本時間の今日の日付（YYYY-MM-DD）を返す"""
    return datetime.datetime.now(JST).strftime("%Y-%m-%d")




# 画面の基本設定（必ずスクリプトの最初に記述する）
st.set_page_config(
    page_title="Keepメモ＆AI文字起こし（Obsidian連携）",
    page_icon="📝",
    layout="wide",
)




# 見た目の調整（文字サイズ・録音ボタンの大きさ）
# 数値を変えるだけで調整できます（rem=文字の大きさ、px=ボタンの大きさ）
st.markdown(
    """
    <style>
    /* ページ見出し（タイトル） */
    .stApp h1 { font-size: 1.7rem !important; }
    /* 書き出した議事録・文字起こし内の見出し */
    [data-testid="stMarkdownContainer"] h1 { font-size: 1.4rem !important; }
    [data-testid="stMarkdownContainer"] h2 { font-size: 1.2rem !important; }
    [data-testid="stMarkdownContainer"] h3 { font-size: 1.05rem !important; }
    /* 録音（マイク・停止）ボタンを大きくする */
    .st-key-rec_input button,
    [data-testid="stAudioInput"] button {
        min-width: 64px !important;
        min-height: 64px !important;
    }
    .st-key-rec_input button svg,
    [data-testid="stAudioInput"] button svg {
        width: 36px !important;
        height: 36px !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)




# ==========================================
# 1. パスワード認証ブロック
# ==========================================
def check_password():
    """SecretsにAPP_PASSWORDが設定されている場合のみログイン画面を表示する"""
    target_password = st.secrets.get("APP_PASSWORD", "")
    if not target_password:
        return True


    if st.session_state.get("password_correct", False):
        return True


    st.title("🔒 ログイン")
    st.caption("このアプリを利用するにはパスワードを入力してください。")
    pwd = st.text_input("パスワード", type="password")


    if st.button("ログイン", type="primary"):
        if hmac.compare_digest(pwd, target_password):
            st.session_state["password_correct"] = True
            st.rerun()
        else:
            st.error("パスワードが違います。")
    return False




if not check_password():
    st.stop()




def wav_info(data: bytes):
    """WAVデータの録音時間（秒）とサイズ（MB）を返す。失敗時は (None, サイズ)"""
    size_mb = len(data) / 1024 / 1024
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            return w.getnframes() / float(w.getframerate()), size_mb
    except Exception:
        return None, size_mb




def generate_metadata(client, model, text: str):
    """文字起こし結果から、タイトル・タグ・キーワードをAIに考えてもらう。失敗しても None を返すだけ"""
    meta_prompt = f"""
    以下は会議や音声メモの内容です。Obsidianでの検索に役立つ情報をJSONだけで返してください。
    【ルール】
    ・title：内容を表す短いタイトル（25文字以内）。日付は含めない。
    ・tags：タグ候補を3〜5個。日本語の短い名詞で、スペース・記号・#は使わない。
    ・keywords：重要な固有名詞や用語を3〜5個。
    ・内容にないことは創作しない。
    【出力形式】
    {{"title": "...", "tags": ["...", "..."], "keywords": ["...", "..."]}}


    【内容】
    {text[:30000]}
    """
    try:
        res = client.models.generate_content(
            model=model,
            contents=meta_prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        data = json.loads(res.text)
        return data if isinstance(data, dict) else None
    except Exception:
        return None




def clean_tag(tag) -> str:
    """Obsidianで使えるタグ文字（文字・数字・_ - /）だけを残す"""
    return re.sub(r"[^\w\-/]", "", str(tag).replace(" ", "").replace("\u3000", ""))




def clean_list(items, limit: int = 5, tag: bool = False):
    """重複・空要素を除いて最大 limit 個のリストにする"""
    out = []
    for item in items or []:
        value = clean_tag(item) if tag else str(item).strip()
        value = value.replace("[", "").replace("]", "").replace('"', "")
        if value and value not in out:
            out.append(value)
    return out[:limit]




def with_date_prefix(title: str, date_str: str) -> str:
    """タイトルの先頭に必ず日付（YYYY-MM-DD）を付ける。すでに日付があれば重ねない"""
    title = title.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", title):
        return title
    return f"{date_str}_{title}" if title else date_str




def yaml_quote(value: str) -> str:
    """YAMLの文字列として安全に囲む"""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'




def sanitize_filename(name: str, default: str = "note") -> str:
    """ファイル名に使えない文字を除去する"""
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip()
    return cleaned if cleaned else default




# ==========================================
# 2. サイドバー（機能切り替え・APIキー・モデル・ログアウト）
# ==========================================
with st.sidebar:
    st.header("🧭 機能切り替え")
    app_mode = st.selectbox(
        "使用する機能を選択",
        ["🎙️ AI音声文字起こし＆議事録", "📝 Keep風 ToDoメモ"],
    )


    st.divider()
    st.header("⚙️ 設定")
    api_key = str(st.secrets.get("GEMINI_API_KEY", "")).strip()
    if api_key:
        st.success("APIキーはSecretsから読み込み済みです")
    else:
        api_key = st.text_input("Gemini APIキーを入力", type="password").strip()


    # Secretsに GEMINI_MODEL があればそれを初期選択にする
    secret_model = str(st.secrets.get("GEMINI_MODEL", DEFAULT_MODEL)).strip() or DEFAULT_MODEL
    option_labels = list(MODEL_OPTIONS.keys())
    option_values = list(MODEL_OPTIONS.values())


    if secret_model in option_values:
        default_idx = option_values.index(secret_model)
    else:
        default_idx = option_values.index("custom")


    selected_label = st.selectbox(
        "使用モデルを選択",
        option_labels,
        index=default_idx,
        help="無料枠では Flash がバランス良くおすすめです。制限エラー（429）が出たら Flash-Lite に切り替えてください。",
    )


    if MODEL_OPTIONS[selected_label] == "custom":
        fallback_custom = secret_model if secret_model not in option_values else DEFAULT_MODEL
        model_name = st.text_input(
            "モデルIDを入力",
            value=fallback_custom,
            placeholder="例：gemini-2.5-flash",
        ).strip() or DEFAULT_MODEL
    else:
        model_name = MODEL_OPTIONS[selected_label]


    st.caption(f"現在のモデルID: `{model_name}`")


    if st.secrets.get("APP_PASSWORD", ""):
        st.divider()
        if st.button("ログアウト"):
            st.session_state["password_correct"] = False
            st.rerun()




# ==========================================
# 3. 機能A：AI音声文字起こし＆議事録（Obsidian用 .md 出力）
# ==========================================
if app_mode == "🎙️ AI音声文字起こし＆議事録":
    st.title("🎙️ AI音声文字起こし＆議事録作成")
    st.caption("音声ファイルをアップロードすると、Gemini APIが解析し、Obsidian用のMarkdown（.md）で保存できます。")


    note_title = st.text_input(
        "保存時のノートタイトル（省略時はAIが自動命名。先頭に日付が自動で付きます）",
        placeholder="例：定例ミーティング議事録",
    )
    use_ai_meta = st.checkbox(
        "🏷️ AIでタイトル・タグ・キーワードを自動生成する（Obsidianでの検索用）",
        value=True,
    )


    mode = st.radio(
        "作成する形式を選択してください：",
        [
            "議事録形式（要約・決定事項・ネクストアクション）",
            "発言全文の文字起こし（句読点・誤字修正）",
        ],
    )


    input_method = st.radio(
        "音声の入力方法を選択してください：",
        ["📁 ファイルをアップロード", "🎤 ブラウザで録音"],
        horizontal=True,
    )


    audio_bytes = None  # 文字起こし対象の音声データ
    audio_name = None  # 元ファイル名（録音の場合は自動命名）


    if input_method == "📁 ファイルをアップロード":
        uploaded_file = st.file_uploader(
            "音声ファイルを選択（mp3 / m4a / wav / mp4 など）",
            type=["mp3", "m4a", "wav", "mp4", "ogg", "webm"],
        )
        if uploaded_file is not None:
            audio_bytes = uploaded_file.getvalue()
            audio_name = uploaded_file.name
            st.audio(audio_bytes)
    else:
        st.info(
            "🎤 下のマイクボタンを押すと録音が始まり、もう一度押すと停止します。"
            "初回はブラウザのマイク使用許可が必要です。"
            "録音中は画面を閉じたりスリープさせたりしないでください。"
        )
        if not hasattr(st, "audio_input"):
            st.error(
                "お使いのStreamlitのバージョンが古く、録音機能を使えません。"
                "requirements.txt に「streamlit>=1.40」を追加して再起動してください。"
            )
        else:
            recorded = st.audio_input("🎤 録音（WAV形式・16kHz）", key="rec_input")
            if recorded is not None:
                audio_bytes = recorded.getvalue()
                stamp = datetime.datetime.now(JST).strftime("%Y%m%d_%H%M%S")
                audio_name = f"recording_{stamp}.wav"


                duration, size_mb = wav_info(audio_bytes)
                if duration is not None:
                    st.caption(f"録音時間: {int(duration // 60)}分{int(duration % 60)}秒 / サイズ: {size_mb:.1f} MB")
                else:
                    st.caption(f"サイズ: {size_mb:.1f} MB")


                st.download_button(
                    label="💾 録音データ（.wav）を保存",
                    data=audio_bytes,
                    file_name=audio_name,
                    mime="audio/wav",
                )


    if audio_bytes is not None:
        if st.button("🚀 文字起こし・作成を実行", type="primary"):
            if not api_key:
                st.error("左側のサイドバー（またはSecrets）にGemini APIキーを設定してください。")
                st.stop()


            with st.spinner(f"音声をアップロードして {model_name} で解析中...（数分かかる場合があります）"):
                tmp_path = None
                audio_file = None
                client = None
                try:
                    suffix = os.path.splitext(audio_name)[1] or ".wav"
                    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                        tmp.write(audio_bytes)
                        tmp_path = tmp.name


                    client = genai.Client(api_key=api_key)
                    audio_file = client.files.upload(file=tmp_path)


                    if "議事録形式" in mode:
                        prompt = """
                        この音声データの内容を聞き取り、ビジネス用の議事録にまとめてください。
                        【ルール】
                        ・事実関係や発言の意図を変えず、推測で内容を創作しないこと。
                        ・句読点や改行を整え、読みやすい日本語にすること。
                        【出力フォーマット】
                        ## 1. 会議の概要・結論（3〜5行）
                        ## 2. 決定事項（箇条書き）
                        ## 3. ネクストアクション（担当者・内容・期限）
                        ## 4. 主な議論の詳細（トピック別に見出しをつけて整理）
                        """
                    else:
                        prompt = """
                        この音声データの発言内容を、省略せずにすべて文字起こししてください。
                        【ルール】
                        ・「えーと」「あのー」などのフィラー（つなぎ言葉）は削除すること。
                        ・適切な句読点（「、」「。」）と改行を補うこと。
                        ・話者が切り替わるタイミングがわかる場合は改行して区別すること。
                        """


                    response = client.models.generate_content(
                        model=model_name,
                        contents=[audio_file, prompt],
                    )


                    today_str = today_jst()
                    kind = "議事録" if "議事録形式" in mode else "文字起こし"
                    body_text = response.text


                    # AIによるタイトル・タグ・キーワード生成（失敗しても本文は保存される）
                    meta = generate_metadata(client, model_name, body_text) if use_ai_meta else None
                    meta = meta or {}
                    if use_ai_meta and not meta:
                        st.warning("タイトル・タグの自動生成に失敗したため、既定の内容で保存します。")


                    # タイトル：手入力 > AI生成 > 既定名 の順に採用し、必ず先頭に日付を付ける
                    base_title = note_title.strip() or str(meta.get("title", "")).strip() or kind
                    final_title = with_date_prefix(base_title, today_str)


                    tags = clean_list([kind, "音声メモ"] + list(meta.get("tags", []) or []), limit=7, tag=True)
                    keywords = clean_list(meta.get("keywords", []), limit=5)


                    # Obsidianのプロパティ（YAML）
                    front_lines = [
                        "---",
                        f"title: {yaml_quote(final_title)}",
                        f"date: {today_str}",
                        f"tags: [{', '.join(tags)}]",
                        f"source: {yaml_quote(audio_name)}",
                        f"model: {yaml_quote(model_name)}",
                    ]
                    if keywords:
                        front_lines.append("keywords: [" + ", ".join(yaml_quote(f"[[{k}]]") for k in keywords) + "]")
                    front_lines.append("---")
                    frontmatter = "\n".join(front_lines)


                    body_md = f"# {final_title}\n\n- 作成日: {today_str}\n- 元ファイル: {audio_name}\n"
                    if keywords:
                        body_md += "- 関連キーワード: " + " ".join(f"[[{k}]]" for k in keywords) + "\n"
                    body_md += f"\n---\n\n{body_text}\n"


                    st.session_state["transcript_result"] = frontmatter + "\n\n" + body_md
                    st.session_state["transcript_preview"] = body_md
                    st.session_state["transcript_frontmatter"] = frontmatter
                    st.session_state["transcript_filename"] = f"{sanitize_filename(final_title)}.md"
                    st.success(f"完了しました！（使用モデル: {model_name}）")


                except Exception as e:
                    st.error(f"エラーが発生しました: {e}")
                    st.code(traceback.format_exc())
                finally:
                    # プライバシー保護のため、成功・失敗に関わらず
                    # APIサーバー上のファイルと一時ファイルを必ず削除する
                    if client is not None and audio_file is not None:
                        try:
                            client.files.delete(name=audio_file.name)
                        except Exception:
                            pass
                    if tmp_path and os.path.exists(tmp_path):
                        os.remove(tmp_path)


    if st.session_state.get("transcript_result"):
        st.divider()
        with st.expander("🏷️ Obsidianプロパティ（タイトル・タグ・キーワード）", expanded=True):
            st.code(st.session_state.get("transcript_frontmatter", ""), language="yaml")
        st.markdown(st.session_state.get("transcript_preview", st.session_state["transcript_result"]))
        st.download_button(
            label="📥 Obsidian用ファイル（.md）でダウンロード",
            data=st.session_state["transcript_result"],
            file_name=st.session_state.get("transcript_filename", "minutes.md"),
            mime="text/markdown",
        )




# ==========================================
# 4. 機能B：Keep風 ToDoメモ（Obsidian用 .md 出力）
# ==========================================
else:
    st.title("📝 Keep風 ToDoメモ")
    st.caption("メモやToDoをカード形式で整理し、Obsidian用のMarkdown（.md）としてダウンロードできます。（※ブラウザを閉じるとリセットされるため、必要なメモは .md で保存してください）")


    if "keep_cards" not in st.session_state:
        st.session_state["keep_cards"] = []


    with st.container(border=True):
        memo_title = st.text_input("タイトル", placeholder="例：買い物リスト / アイデアメモ")
        memo_items = st.text_area(
            "タスク・メモ（1行につき1つのチェックボックスになります）",
            height=120,
            placeholder="牛乳を買う\n資料のレビューを依頼する\nObsidianに保存する",
        )
        memo_tags = st.text_input("タグ（任意・半角スペース区切り）", placeholder="例：todo 仕事")


        if st.button("➕ カードを追加", type="primary"):
            lines = [line.strip() for line in memo_items.splitlines() if line.strip()]
            if not lines:
                st.warning("タスク・メモを1行以上入力してください。")
            else:
                card_title = memo_title.strip() if memo_title.strip() else "無題のメモ"
                st.session_state["keep_cards"].append(
                    {
                        "id": int(datetime.datetime.now().timestamp() * 1000),
                        "title": card_title,
                        "tags": memo_tags.strip(),
                        "todos": [{"text": line, "done": False} for line in lines],
                    }
                )
                st.rerun()


    cards = st.session_state["keep_cards"]
    if not cards:
        st.info("まだカードがありません。上の入力欄からメモを追加してください。")
    else:
        cols = st.columns(3)
        for idx, card in enumerate(cards):
            with cols[idx % 3]:
                with st.container(border=True):
                    st.subheader(f"📌 {card['title']}")
                    if card["tags"]:
                        st.caption(f"🏷️ {card['tags']}")


                    for t_idx, todo in enumerate(card["todos"]):
                        checked = st.checkbox(
                            todo["text"],
                            value=todo["done"],
                            key=f"todo_{card['id']}_{t_idx}",
                        )
                        card["todos"][t_idx]["done"] = checked


                    # Obsidian用 Markdown (.md) 生成
                    today_str = today_jst()
                    md_lines = []
                    if card["tags"]:
                        tag_list = " ".join(
                            t if t.startswith("#") else f"#{t}" for t in card["tags"].split()
                        )
                        md_lines.append(tag_list)
                        md_lines.append("")
                    md_lines.append(f"# {card['title']}")
                    md_lines.append(f"- 作成日: {today_str}")
                    md_lines.append("")
                    for todo in card["todos"]:
                        mark = "x" if todo["done"] else " "
                        md_lines.append(f"- [{mark}] {todo['text']}")
                    md_text = "\n".join(md_lines) + "\n"


                    c1, c2 = st.columns(2)
                    with c1:
                        st.download_button(
                            label="📥 .md 保存",
                            data=md_text,
                            file_name=f"{sanitize_filename(card['title'])}.md",
                            mime="text/markdown",
                            key=f"dl_{card['id']}",
                        )
                    with c2:
                        if st.button("🗑️ 削除", key=f"del_{card['id']}"):
                            st.session_state["keep_cards"] = [
                                c for c in cards if c["id"] != card["id"]
                            ]
                            st.rerun()