import os
import streamlit as st
import pandas as pd
from datetime import date

from modules.json_to_excel import extract_to_excel_flattened as gen_excel
from modules.pdf_to_excel import extract_pdf_manifest_to_excel as gen_pdf_excel
from tools.tools import getDB, align_data, show_mapping_dialog, clean_dataframe_types
from modules.genBorderaux import generate_brd
from modules.genDebarq import gen_table_deb
from modules.genPv import generate_daily_pv
from tools.tools import get_display_name

from assets.constants.constants import (
    PATH_BRDX, PATH_PVS, PATH_TEMPLATES,
    PATH_DEBRQ, UPLOAD_DIR, DB_PATH, COLUMNS
)


def docGeneration(clear_downloads_func):

    if "inserted_file" not in st.session_state:
        st.session_state.inserted_file = None
    if "final_mapping" not in st.session_state:
        st.session_state.final_mapping = {}
    if "uploader_key" not in st.session_state:
        st.session_state.uploader_key = 0

    # Optional metadata inputs for PDF manifests (since Escale & Date aren't in the PDF)
    with st.expander("⚙️ PDF Import Options (Optional)", expanded=False):
        opt_c1, opt_c2, opt_c3, opt_c4 = st.columns(4)
        pdf_escale = opt_c1.text_input("Escale", value="-", key="pdf_opt_escale")
        pdf_date = opt_c2.text_input("Date (YYYY-MM-DD)", value="-", key="pdf_opt_date")
        pdf_imo = opt_c3.text_input("IMO Override", value="", key="pdf_opt_imo")
        pdf_cargo_type = opt_c4.selectbox("Cargo Type", ["diver", "roro"], key="pdf_opt_cargo")

    # 1. Upload Logic (XLSX / CSV / JSON / PDF)
    st.session_state.uploaded_file = st.file_uploader(
        "Upload XLSX/CSV/JSON/PDF Ship Data",
        type=["xlsx", "csv", "json", "pdf"],
        on_change=clear_downloads_func,
        key=f"uploader_{st.session_state.uploader_key}"
    )

    if st.session_state.uploaded_file and not st.session_state.get("final_mapping", False):
        filename = st.session_state.uploaded_file.name
        lower_name = filename.lower()

        if lower_name.endswith(".json"):
            excel_name = os.path.splitext(filename)[0] + ".xlsx"
            save_path = os.path.join(UPLOAD_DIR, excel_name)
            gen_excel(st.session_state.uploaded_file, save_path, st_upload=True)
            st.success(f"JSON converted and saved as: {excel_name}")
            st.session_state.inserted_file = excel_name
            st.session_state.trigger_mapping = True
            st.session_state.uploader_key += 1

        elif lower_name.endswith(".pdf"):
            excel_name = os.path.splitext(filename)[0] + ".xlsx"
            save_path = os.path.join(UPLOAD_DIR, excel_name)
            try:
                gen_pdf_excel(
                    st.session_state.uploaded_file,
                    save_path,
                    escale=pdf_escale,
                    manifest_date=pdf_date,
                    imo=pdf_imo,
                    cargo_type=pdf_cargo_type,
                )
                st.success(f"PDF manifest extracted and saved as: {excel_name}")
                st.session_state.inserted_file = excel_name
                # Set to False if you want to skip column mapping since PDF columns already match COLUMNS
                st.session_state.trigger_mapping = True
                st.session_state.uploader_key += 1
            except Exception as e:
                st.error(f"PDF extraction failed: {e}")

        else:
            save_path = os.path.join(UPLOAD_DIR, filename)
            with open(save_path, "wb") as f:
                f.write(st.session_state.uploaded_file.getbuffer())
            st.success(f"Saved {filename}")
            st.session_state.inserted_file = filename
            st.session_state.trigger_mapping = True
            st.session_state.uploader_key += 1

    # 2. List and Select Files
    files = os.listdir(UPLOAD_DIR)
    if files:
        file_display_map = {get_display_name(f): f for f in files}
        display_names = list(file_display_map.keys())
        default_index = 0
        if st.session_state.uploaded_file and st.session_state.inserted_file in files:
            inserted_display_name = get_display_name(st.session_state.inserted_file)
            if inserted_display_name in display_names:
                default_index = display_names.index(inserted_display_name)

        selected_display_name = st.selectbox(
            "Select a ship file to operate on:",
            display_names,
            index=default_index,
            on_change=clear_downloads_func,
            key="file_selector_widget"
        )

        st.session_state.selected_file = file_display_map[selected_display_name]
        file_path = os.path.join(UPLOAD_DIR, st.session_state.selected_file)

        # Load Data
        df_raw = (
            pd.read_excel(file_path)
            if st.session_state.selected_file.lower().endswith(".xlsx")
            else pd.read_csv(file_path)
        )

        molded_df = df_raw
        trigger = st.session_state.get("trigger_mapping", False)

        # TRIGGER DIALOG ONLY ON NEW UPLOAD
        if st.session_state.inserted_file and trigger:
            show_mapping_dialog(df_raw)
            st.stop()

        if not trigger and st.session_state.inserted_file:
            st.toast("inside final mapping")
            st.session_state.inserted_file = None
            st.session_state.trigger_mapping = False

            final_mp = st.session_state.get("final_mapping", {})
            molded_df, success = align_data(df_raw, final_mp)
            if os.path.exists(file_path):
                os.remove(file_path)

            if len(final_mp) and success:
                st.success("Data Aligned Successfully!")
                df_out = molded_df.reindex(columns=COLUMNS).fillna("-")
                mapped_target_cols = set(final_mp.values())
                unmapped_cols = [col for col in df_out.columns if col not in mapped_target_cols]
                molded_df = clean_dataframe_types(df_out, only_cols=unmapped_cols)

                molded_df.to_excel(file_path, index=False)
                st.session_state.final_mapping = {}

            st.rerun()

        del df_raw

        # CRUD Operations
        st.write(f"**Editing:** `{st.session_state.selected_file}`")

        with st.popover("🔍 Filter Table Options", use_container_width=True):
            filtered_df = molded_df.copy()
            cols = st.columns(3)

            for i, column in enumerate(molded_df.columns):
                if column == "_select":
                    continue

                unique_values = molded_df[column].unique().tolist()
                with cols[i % 3]:
                    selected_values = st.multiselect(
                        f"Filter {column}",
                        options=unique_values,
                        default=[],
                        key=f"filter_{column}_{i}"
                    )

                if selected_values:
                    filtered_df = filtered_df[filtered_df[column].isin(selected_values)]

        filtered_df = filtered_df.reset_index(drop=True)

        try:
            edited_df = st.data_editor(
                filtered_df,
                num_rows="dynamic",
                key="single_file_editor",
                width="stretch",
                hide_index=True,
                column_config={
                    "NAVIRE": st.column_config.TextColumn("🚢 Navire", width="small"),
                    "B/L": st.column_config.TextColumn("📄 B/L", width="medium"),
                    "DESIGNATION": st.column_config.TextColumn("📦 Désignation", width="large"),
                    "QUANTITE": st.column_config.NumberColumn("🔢 Quantité", format="%d", width="small"),
                    "TONAGE": st.column_config.NumberColumn("⚖️ Tonnage", format="%.2f T", width="small"),
                    "CLIENT": st.column_config.TextColumn("👤 Client", width="medium"),
                    "CHASSIS/SERIAL": st.column_config.TextColumn("🔧 Chassis/Serial", width="medium"),
                },
            )
        except Exception as e:
            st.error(f"Error in data editor: {e}")
            edited_df = None

        col1, col2, col3, col4, col5 = st.columns(5)

        # --- SAVE CHANGES ---
        if col1.button("💾 Save Changes", key="btn_save"):
            st.toast("File Updated!")

            st.session_state.uploaded_file = None
            st.session_state.trigger_mapping = False
            st.session_state.inserted_file = None
            st.session_state.final_mapping = {}

            global_db = getDB()
            global_db = global_db.reindex(columns=COLUMNS)
            updated_global = pd.concat([global_db, edited_df], ignore_index=True).drop_duplicates()

            edited_df.to_excel(file_path, index=False)
            updated_global.to_excel(DB_PATH, index=False)

            st.toast("File and Global Database Updated!")
            clear_downloads_func()

        # --- OPERATION 2 ---
        if col2.button("📋 Gen. Debarquement", key="btn_debarq"):
            generated_path = gen_table_deb(file_path)
            st.session_state.active_download = {
                "path": generated_path,
                "label": "📥 Download Debarquement (Excel)",
                "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            }
            st.info("Debarquement Table Generated")

        # --- OPERATION 3: GENERATE BORDERAUX ---
        if col3.button("📜 Gen. Borderaux", key="btn_brd"):
            generated_path = generate_brd(
                file_path, sheet_name=0, template_name="template.docx"
            )
            st.session_state.active_download = {
                "path": generated_path,
                "label": "📥 Download Bordereau (Word)",
                "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            }
            st.success("Bordereau Generated!")

        # --- OPERATION 4 ---
        if col4.button("📝 Gen. Daily PVs", key="btn_pvs"):
            generated_path = generate_daily_pv(file_path)
            st.session_state.active_download = {
                "path": generated_path,
                "label": f"📥 Download {os.path.basename(file_path)}",
                "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            }
            st.success(f"PV Generated in folder: {os.path.basename(file_path)}")
            st.info("Gen. Daily PVs")

        # --- OPERATION 5: DELETE FILE ---
        with col5:
            c1, c2 = st.columns([1, 2])
            with c1:
                confirm_delete = st.checkbox(
                    "Confirmer la suppression", key="check_del", label_visibility="collapsed"
                )
            with c2:
                if st.button("🗑️ Delete", key="btn_delete", type="secondary", disabled=not confirm_delete):
                    try:
                        os.remove(file_path)
                        st.toast(f"Deleted {st.session_state.selected_file}")
                        clear_downloads_func()
                        st.rerun()
                    except Exception as e:
                        st.error(f"Error: {e}")

        # 3. DYNAMIC DOWNLOAD BUTTON
        if "active_download" in st.session_state and st.session_state.active_download:
            st.divider()
            file_info = st.session_state.active_download
            if os.path.exists(file_info["path"]):
                with open(file_info["path"], "rb") as f:
                    st.download_button(
                        label=file_info["label"],
                        data=f.read(),
                        file_name=os.path.basename(file_info["path"]),
                        mime=file_info["mime"],
                        type="primary",
                        key="dl_button_dynamic"
                    )
            else:
                st.error("Generated file not found. Please regenerate.")
