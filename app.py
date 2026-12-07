import streamlit as st


st.title("Hello Streamlit")
name = st.text_input("名前を入力してください")
if name:
    st.write(f"こんにちは、{name}さん!")