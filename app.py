import datetime
import hmac
import io
import json
import os
import re
import tempfile
import time
import traceback
import wave
from zoneinfo import ZoneInfo


import streamlit as st
from google import genai
from google.genai import types

# 起動時に最初に選ばれるモデル（Secretsの GEMINI_MODEL があればそちらが優先）。
# 一覧に無い場合は、安定版のFlashが自動で選ばれる。
PREFERRED_DEFAULT_MODEL = "gemini-3.5-flash"

# 1回のAI呼び出しを待つ上限（秒）。超えたら次のモデルに切り替える
GENERATE_TIMEOUT_SEC = 300

ALLOWED_AUDIO_EXTS = {
    ".m4a", ".mp3", ".wav", ".mp4", ".ogg", ".webm", ".aac", ".flac",
    ".opus", ".mpga", ".3ga", ".3gp", ".amr",
}
# Pythonが拡張子からMIMEタイプを判定できない形式の指定
UPLOAD_MIME_OVERRIDES = {
    ".3ga": "audio/3gpp",
    ".3gp": "audio/3gpp",
    ".amr": "audio/amr",
    ".opus": "audio/ogg",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".mpga": "audio/mpeg",
}




# 通信エラー時やAPIキー未入力時に使う予備モデル一覧
FALLBACK_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
    "gemini-3.5-flash-lite",
]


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
    /* 実行ボタンを大きく・横幅いっぱいにして、スマホで押しやすくする */
    .st-key-run_btn,
    .st-key-run_btn [data-testid="stButton"] { width: 100% !important; }
    .st-key-run_btn button {
        width: 100% !important;
        min-height: 56px !important;
        font-size: 1.1rem !important;
    }
    /* 画面上部の余白を詰めて、1画面にたくさん表示する */
    .block-container { padding-top: 3.5rem !important; }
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




# ==========================================
# 2. モデル自動取得＆並び替えヘルパー
# ==========================================
def model_sort_key(model_id: str):
    """新しい世代の Flash -> Flash-Lite -> Pro の順に並べるための優先度キー"""
    m = model_id.lower()
    # バージョン番号を抽出（例: gemini-2.5-flash -> (2, 5)）
    ver_match = re.search(r"gemini-(\d+)(?:\.(\d+))?", m)
    major = int(ver_match.group(1)) if ver_match else 0
    minor = int(ver_match.group(2)) if (ver_match and ver_match.group(2)) else 0


    # 種類の優先度（小さいほど上）
    if "flash" in m and "lite" not in m:
        tier = 0
    elif "flash-lite" in m or "lite" in m:
        tier = 1
    elif "pro" in m:
        tier = 2
    else:
        tier = 3


    # preview / exp より安定版を少し優先
    is_preview = 1 if ("preview" in m or "exp" in m) else 0
    return (-major, -minor, tier, is_preview, m)




def format_model_label(model_id: str) -> str:
    """プルダウン用の分かりやすいラベルを作る"""
    m = model_id.lower()
    if "flash" in m and "lite" not in m and "preview" not in m and "exp" not in m:
        badge = " ★バランスおすすめ"
    elif "lite" in m and "preview" not in m:
        badge = " ⚡高速・回数重視"
    elif "pro" in m and "preview" not in m:
        badge = " 🎯高精度"
    else:
        badge = ""
    return f"{model_id}{badge}"




@st.cache_data(ttl=3600, show_spinner=False)
def fetch_available_models(api_key: str) -> list[str]:
    """Google APIから現在利用可能なGeminiモデル一覧を自動取得する（1時間キャッシュ）"""
    if not api_key:
        return FALLBACK_MODELS.copy()


    # 音声文字起こしに不向きな専用モデルを除外するキーワード
    exclude_keywords = (
        "embedding",
        "imagen",
        "veo",
        "aqa",
        "tts",
        "audio",
        "robotics",
        "computer-use",
        "deep-research",
        "gemma",
        "learnlm",
        "nano",
    )


    try:
        client = genai.Client(api_key=api_key)
        found = []
        for model in client.models.list():
            name = getattr(model, "name", "") or ""
            short_id = name.replace("models/", "")
            if not short_id.startswith("gemini-"):
                continue
            if any(k in short_id.lower() for k in exclude_keywords):
                continue


            # generateContent に対応しているモデルのみ抽出
            actions = getattr(model, "supported_actions", None) or getattr(
                model, "supported_generation_methods", None
            )
            if actions and "generateContent" not in actions:
                continue


            if short_id not in found:
                found.append(short_id)


        if not found:
            return FALLBACK_MODELS.copy()


        found.sort(key=model_sort_key)
        return found
    except Exception:
        return FALLBACK_MODELS.copy()




def wav_info(data: bytes):
    """WAVデータの録音時間（秒）とサイズ（MB）を返す。失敗時は (None, サイズ)"""
    size_mb = len(data) / 1024 / 1024
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            return w.getnframes() / float(w.getframerate()), size_mb
    except Exception:
        return None, size_mb




def generate_metadata(client, model, text: str):
    """文字起こし結果から、タイトル・1行要約・タグ・キーワードをAIに考えてもらう"""
    meta_prompt = f"""
    以下は会議や音声メモの内容です。Obsidianでの検索・一覧表示に役立つ情報をJSONだけで返してください。
    【ルール】
    ・title：内容を表す短いタイトル（25文字以内）。日付は含めない。
    ・summary：全体の要点を1文（50文字以内）で簡潔にまとめる。
    ・tags：タグ候補を3〜5個。日本語の短い名詞で、スペース・記号・#は使わない。
    ・keywords：重要な固有名詞や用語を3〜5個。
    ・内容にないことは創作しない。
    【出力形式】
    {{"title": "...", "summary": "...", "tags": ["...", "..."], "keywords": ["...", "..."]}}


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
# 3. サイドバー（機能切り替え・APIキー・モデル自動取得・ログアウト）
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


    # 利用可能なモデル一覧を自動取得
    available_models = fetch_available_models(api_key)
    secret_model = str(st.secrets.get("GEMINI_MODEL", "")).strip()


    # Secrets指定モデルが一覧に無ければ先頭に追加
    if secret_model and secret_model not in available_models:
        available_models = [secret_model] + available_models


    # プルダウン選択肢を作成（最後に手入力オプションを追加）
    CUSTOM_OPTION = "✏️ その他（モデルIDを直接入力）"
    dropdown_choices = available_models + [CUSTOM_OPTION]


    default_index = 0
    if secret_model and secret_model in dropdown_choices:
        default_index = dropdown_choices.index(secret_model)
    elif PREFERRED_DEFAULT_MODEL in dropdown_choices:
        # コードで指定した既定モデル（一覧に存在する場合）
        default_index = dropdown_choices.index(PREFERRED_DEFAULT_MODEL)
    else:
        # 一覧の先頭は最新世代の preview 版になりやすく、応答が止まることがあるため、
        # 指定が無いときは「安定版の Flash」を優先して初期選択にする
        for _i, _m in enumerate(available_models):
            _ml = _m.lower()
            if "flash" in _ml and not any(k in _ml for k in ("lite", "preview", "exp")):
                default_index = _i
                break


    col_sel, col_ref = st.columns([5, 1])
    with col_sel:
        selected_choice = st.selectbox(
            "使用モデル（自動取得）",
            dropdown_choices,
            index=default_index,
            format_func=lambda x: x if x == CUSTOM_OPTION else format_model_label(x),
            help="APIから現在使えるモデルを自動取得しています。新しい世代が出ると自動で一覧に追加されます。",
        )
    with col_ref:
        st.write("")
        st.write("")
        if st.button("🔄", help="モデル一覧を最新に更新"):
            fetch_available_models.clear()
            st.rerun()


    if selected_choice == CUSTOM_OPTION:
        model_name = (
            st.text_input(
                "モデルIDを入力",
                value=secret_model or available_models[0],
                placeholder="例：gemini-2.5-flash",
            ).strip()
            or available_models[0]
        )
    else:
        model_name = selected_choice


    # おまけ①：制限エラー時の自動リトライ設定
    auto_fallback = st.checkbox(
        "🛡️ 制限エラー時に別モデルで自動再試行",
        value=True,
        help="無料枠の上限（429エラー）や混雑時に、自動で別のFlash/Liteモデルに切り替えて再実行します。",
    )


    if st.secrets.get("APP_PASSWORD", ""):
        st.divider()
        if st.button("ログアウト"):
            st.session_state["password_correct"] = False
            st.rerun()




# ==========================================
# 4. 機能A：AI音声文字起こし＆議事録（Obsidian用 .md 出力）
# ==========================================
if app_mode == "🎙️ AI音声文字起こし＆議事録":
    st.title("🎙️ AI音声文字起こし＆議事録")
    st.caption("音声を入力して「実行」ボタンを押すと、Obsidian用のMarkdown（.md）で保存できます。")

    # 細かい設定は折りたたみにして、スマホでも実行ボタンが上の方に来るようにする
    with st.expander("⚙️ 詳細設定（タイトル・専門用語・タグ生成）", expanded=False):
        note_title = st.text_input(
            "保存時のノートタイトル（省略時はAIが自動命名。先頭に日付が自動で付きます）",
            placeholder="例：定例ミーティング議事録",
        )
        custom_terms = st.text_area(
            "人名・固有名詞・専門用語のメモ（任意・誤変換が減ります）",
            height=70,
            placeholder="例：参加者：田中、佐藤／プロジェクト名：〇〇システム／用語：Obsidian、Streamlit",
        )
        use_ai_meta = st.checkbox(
            "🏷️ AIでタイトル・1行要約・タグ・キーワードを自動生成する（Obsidian用）",
            value=True,
        )

    mode = st.radio(
        "作成する形式：",
        [
            "議事録形式",
            "発言全文の文字起こし",
        ],
        horizontal=True,
        help="議事録形式＝要約・決定事項・ネクストアクションを整理／発言全文＝句読点・誤字を直して全文を書き起こし",
    )

    input_method = st.radio(
        "音声の入力方法：",
        ["📁 ファイルをアップロード", "🎤 ブラウザで録音"],
        horizontal=True,
    )


    audio_bytes = None
    audio_name = None
    rec_to_save = None


    if input_method == "📁 ファイルをアップロード":
        # 拡張子の絞り込み(type=)を付けると、Androidのピッカーで録音ファイルが
        # グレーアウトして選べなくなることがあるため、ここでは絞り込まず、選択後にチェックする
        uploaded_file = st.file_uploader(
            "音声ファイルを選択（m4a / mp3 / wav / mp4 / aac / ogg / flac など）",
            type=None,
            help="Androidは「ファイルを参照」→ 左上の≡ → 内部ストレージ →「Recordings」や「Voice Recorder」フォルダを開くと録音が見つかります。",
        )
        if uploaded_file is not None:
            ext = os.path.splitext(uploaded_file.name)[1].lower()
            if ext not in ALLOWED_AUDIO_EXTS:
                st.error(
                    f"「{ext or '拡張子なし'}」形式は対応していません。"
                    f"対応形式: {', '.join(sorted(e.lstrip('.') for e in ALLOWED_AUDIO_EXTS))}"
                )
            else:
                audio_bytes = uploaded_file.getvalue()
                audio_name = uploaded_file.name
                st.audio(audio_bytes)
                if ext in (".amr", ".3ga", ".3gp"):
                    st.caption("⚠️ この形式はAI側で読み取れない場合があります。失敗したら録音形式をm4aに変更してください。")
    else:
        st.info("🎤 マイクボタンで録音開始／停止。初回はマイク許可が必要です。録音中は画面を閉じないでください。")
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


                rec_to_save = (audio_bytes, audio_name)


    # 実行ボタンは入力欄の直下に置く（音声が無いときは押せない状態で表示）
    run_clicked = st.button(
        "🚀 文字起こし・作成を実行",
        type="primary",
        key="run_btn",
        disabled=(audio_bytes is None),
    )
    if audio_bytes is None:
        st.caption("↑ 音声をアップロードまたは録音すると、実行ボタンが押せるようになります。")
    if rec_to_save:
        st.download_button(
            label="💾 録音データ（.wav）を保存",
            data=rec_to_save[0],
            file_name=rec_to_save[1],
            mime="audio/wav",
        )

    if audio_bytes is not None:
        if run_clicked:
            if not api_key:
                st.error("左側のサイドバー（またはSecrets）にGemini APIキーを設定してください。")
                st.stop()


            start_time = time.time()
            if hasattr(st, "toast"):
                st.toast("解析を開始しました。完了まで画面を閉じないでください。", icon="🚀")
            with st.spinner(f"音声をアップロードして {model_name} で解析中...（数分かかる場合があります）"):
                tmp_path = None
                audio_file = None
                client = None
                try:
                    suffix = os.path.splitext(audio_name)[1] or ".wav"
                    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                        tmp.write(audio_bytes)
                        tmp_path = tmp.name


                    # 応答が返らず「実行中」で止まり続けるのを防ぐため、1回の通信に上限時間を設ける
                    client = genai.Client(
                        api_key=api_key,
                        http_options=types.HttpOptions(timeout=GENERATE_TIMEOUT_SEC * 1000),
                    )
                    _ext = os.path.splitext(tmp_path)[1].lower()
                    if _ext in UPLOAD_MIME_OVERRIDES:
                        audio_file = client.files.upload(
                            file=tmp_path,
                            config=types.UploadFileConfig(mime_type=UPLOAD_MIME_OVERRIDES[_ext]),
                        )
                    else:
                        audio_file = client.files.upload(file=tmp_path)


                    hint_block = ""
                    if custom_terms.strip():
                        hint_block = f"""
                        【固有名詞・専門用語の参考辞書】
                        以下の表記を優先して正確に書き起こしてください：
                        {custom_terms.strip()}
                        """


                    if "議事録形式" in mode:
                        prompt = f"""
                        この音声データの内容を聞き取り、ビジネス用の議事録にまとめてください。
                        【ルール】
                        ・事実関係や発言の意図を変えず、推測で内容を創作しないこと。
                        ・句読点や改行を整え、読みやすい日本語にすること。
                        {hint_block}
                        【出力フォーマット】
                        ## 1. 会議の概要・結論（3〜5行）
                        ## 2. 決定事項（箇条書き）
                        ## 3. ネクストアクション（担当者・内容・期限）
                        ## 4. 主な議論の詳細（トピック別に見出しをつけて整理）
                        """
                    else:
                        prompt = f"""
                        この音声データの発言内容を、省略せずにすべて文字起こししてください。
                        【ルール】
                        ・「えーと」「あのー」などのフィラー（つなぎ言葉）は削除すること。
                        ・適切な句読点（「、」「。」）と改行を補うこと。
                        ・話者が切り替わるタイミングがわかる場合は改行して区別すること。
                        {hint_block}
                        """


                    # 試行するモデル順（選択モデルを先頭に、自動リトライONなら他モデルも候補にする）
                    # 混雑しやすい preview/exp 版は後回しにし、安定版の Flash -> Flash-Lite を優先する
                    candidate_models = [model_name]
                    if auto_fallback:
                        def _fallback_rank(m: str):
                            ml = m.lower()
                            is_pre = 1 if ("preview" in ml or "exp" in ml) else 0
                            is_lite = 1 if "lite" in ml else 0
                            return (is_pre, is_lite)

                        extras = [
                            m for m in available_models
                            if m != model_name and "flash" in m.lower()
                        ]
                        extras.sort(key=_fallback_rank)  # 同順位は新しい世代が先（並び順を維持）
                        for m in extras:
                            candidate_models.append(m)
                            if len(candidate_models) >= 5:
                                break


                    response = None
                    used_model = model_name
                    last_error = None

                    # 一時的な混雑(503等)は同じモデルで待ってから再試行、上限(429)・廃止(404)は次のモデルへ
                    TRANSIENT_CODES = ("503", "500", "504", "UNAVAILABLE", "DEADLINE_EXCEEDED")
                    SWITCH_CODES = ("429", "404", "RESOURCE_EXHAUSTED", "NOT_FOUND")
                    RETRIES_PER_MODEL = 3
                    WAIT_SECONDS = (5, 15, 30)

                    status_box = st.empty()
                    for idx, try_model in enumerate(candidate_models):
                        for attempt in range(RETRIES_PER_MODEL):
                            try:
                                response = client.models.generate_content(
                                    model=try_model,
                                    contents=[audio_file, prompt],
                                )
                                used_model = try_model
                                break
                            except Exception as api_err:
                                last_error = api_err
                                err_str = str(api_err)
                                if any(k in err_str.lower() for k in ("timeout", "timed out")):
                                    status_box.warning(
                                        f"`{try_model}` から{GENERATE_TIMEOUT_SEC}秒以内に応答がありませんでした。別のモデルに切り替えます..."
                                    )
                                    break  # 同じモデルでは待たず、次のモデルへ
                                if any(c in err_str for c in TRANSIENT_CODES):
                                    if attempt < RETRIES_PER_MODEL - 1:
                                        wait = WAIT_SECONDS[attempt]
                                        status_box.info(
                                            f"`{try_model}` が混雑中です。{wait}秒待って再試行します"
                                            f"（{attempt + 1}/{RETRIES_PER_MODEL - 1}回目）..."
                                        )
                                        time.sleep(wait)
                                        continue
                                    break  # このモデルは諦めて次のモデルへ
                                if any(c in err_str for c in SWITCH_CODES):
                                    break  # 次のモデルへ
                                raise  # 想定外のエラーはそのまま表示
                        if response is not None:
                            if idx > 0:
                                st.info(f"選択モデルが混雑・制限中だったため、`{used_model}` に自動切り替えして完了しました。")
                            break

                    status_box.empty()

                    if response is None:
                        if last_error is not None and any(k in str(last_error).lower() for k in ("timeout", "timed out")):
                            raise RuntimeError(
                                f"試したモデルすべてで{GENERATE_TIMEOUT_SEC}秒以内に応答がありませんでした。"
                                "音声が長い場合は分割するか、時間をおいて再度お試しください。"
                                f"\n試したモデル: {', '.join(candidate_models)}"
                            ) from last_error
                        if last_error is not None and any(c in str(last_error) for c in TRANSIENT_CODES):
                            raise RuntimeError(
                                "Gemini側のサーバーが混雑しています（503）。試したモデルすべてで応答がありませんでした。"
                                "数分〜数十分おいてから、もう一度お試しください。"
                                f"\n試したモデル: {', '.join(candidate_models)}"
                            ) from last_error
                        if last_error is not None:
                            raise last_error
                        raise RuntimeError("AIから応答を取得できませんでした。")


                    today_str = today_jst()
                    kind = "議事録" if "議事録形式" in mode else "文字起こし"
                    body_text = response.text


                    # AIによるタイトル・1行要約・タグ・キーワード生成
                    meta = generate_metadata(client, used_model, body_text) if use_ai_meta else None
                    meta = meta or {}
                    if use_ai_meta and not meta:
                        st.warning("タイトル・タグの自動生成に失敗したため、既定の内容で保存します。")


                    base_title = note_title.strip() or str(meta.get("title", "")).strip() or kind
                    final_title = with_date_prefix(base_title, today_str)
                    summary_text = str(meta.get("summary", "")).strip()


                    tags = clean_list([kind, "音声メモ"] + list(meta.get("tags", []) or []), limit=7, tag=True)
                    keywords = clean_list(meta.get("keywords", []), limit=5)


                    # Obsidianのプロパティ（YAML）
                    front_lines = [
                        "---",
                        f"title: {yaml_quote(final_title)}",
                        f"date: {today_str}",
                    ]
                    if summary_text:
                        front_lines.append(f"summary: {yaml_quote(summary_text)}")
                    front_lines.extend(
                        [
                            f"tags: [{', '.join(tags)}]",
                            f"source: {yaml_quote(audio_name)}",
                            f"model: {yaml_quote(used_model)}",
                        ]
                    )
                    if keywords:
                        front_lines.append("keywords: [" + ", ".join(yaml_quote(f"[[{k}]]") for k in keywords) + "]")
                    front_lines.append("---")
                    frontmatter = "\n".join(front_lines)


                    body_md = f"# {final_title}\n\n- 作成日: {today_str}\n- 元ファイル: {audio_name}\n"
                    if summary_text:
                        body_md += f"- 要約: {summary_text}\n"
                    if keywords:
                        body_md += "- 関連キーワード: " + " ".join(f"[[{k}]]" for k in keywords) + "\n"
                    body_md += f"\n---\n\n{body_text}\n"


                    elapsed = time.time() - start_time
                    st.session_state["transcript_result"] = frontmatter + "\n\n" + body_md
                    st.session_state["transcript_preview"] = body_md
                    st.session_state["transcript_frontmatter"] = frontmatter
                    st.session_state["transcript_filename"] = f"{sanitize_filename(final_title)}.md"
                    st.session_state["transcript_stats"] = (
                        f"使用モデル: `{used_model}` / 処理時間: {elapsed:.1f}秒 / 文字数: {len(body_text):,}文字"
                    )
                    st.success("完了しました！")


                except Exception as e:
                    st.error(f"エラーが発生しました: {e}")
                    st.code(traceback.format_exc())
                finally:
                    # プライバシー保護のため、APIサーバー上のファイルと一時ファイルを必ず削除
                    if client is not None and audio_file is not None:
                        try:
                            client.files.delete(name=audio_file.name)
                        except Exception:
                            pass
                    if tmp_path and os.path.exists(tmp_path):
                        os.remove(tmp_path)


    if st.session_state.get("transcript_result"):
        st.divider()
        if st.session_state.get("transcript_stats"):
            st.caption(st.session_state["transcript_stats"])
        # スマホで長い本文を最後までスクロールしなくても保存できるよう、先に配置する
        st.download_button(
            label="📥 Obsidian用ファイル（.md）でダウンロード",
            data=st.session_state["transcript_result"],
            file_name=st.session_state.get("transcript_filename", "minutes.md"),
            mime="text/markdown",
            type="primary",
        )
        with st.expander("🏷️ Obsidianプロパティ（タイトル・要約・タグ・キーワード）", expanded=False):
            st.code(st.session_state.get("transcript_frontmatter", ""), language="yaml")
        st.markdown(st.session_state.get("transcript_preview", st.session_state["transcript_result"]))




# ==========================================
# 5. 機能B：Keep風 ToDoメモ（Obsidian用 .md 出力）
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