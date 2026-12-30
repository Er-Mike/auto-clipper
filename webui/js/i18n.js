// Bilingual (EN / IT) UI localization dictionary for Pipeline AI Instructions & Reference Photos (Face ID).

export const TRANSLATIONS = {
  en: {
    ai_instructions_label: "AI Clip Instructions",
    ai_instructions_clear: "Clear",
    ai_instructions_placeholder:
      'e.g. "Clips must include moments where X happens" or "Tizio\'s face visible for at least 5 seconds"',
    ai_instructions_hint_html:
      'Semantic/event instructions (EN or IT) work in <span class="mono">llm</span> / <span class="mono">hybrid</span> / <span class="mono">ollama</span> / <span class="mono">manual</span> modes; face-duration rules are checked locally on video frames.',
    min_face_label: "Min. face on camera (s)",

    face_refs_title: "Reference Photos (Face ID)",
    face_refs_badge_auto: "Auto-match",
    face_refs_badge_selected: "{count} selected",
    face_refs_name_placeholder: "Person name (e.g. Tizio)",
    face_refs_choose_photo: "Choose photo",
    face_refs_add_btn: "Add Photo",
    face_refs_adding_btn: "Checking face...",
    face_refs_empty: "No reference photos saved yet.",
    face_refs_hint:
      'Mention a saved name in AI instructions (e.g. "Tizio\'s face for 5s") or click a photo to filter clips for that person.',
    face_refs_toggle_title: "Click to toggle forced filtering for {name}",
    face_refs_delete_title: "Delete {name}",
    face_refs_err_name: "Enter a person name first.",
    face_refs_err_file: "Choose an image file (JPG, PNG, or WEBP) first.",
    face_refs_err_size: "Photo exceeds the 10 MB size limit.",
    face_refs_toast_added: "Saved reference photo for {name}",
    face_refs_toast_deleted: "Deleted reference photo {name}",
  },
  it: {
    ai_instructions_label: "Istruzioni AI per le Clip",
    ai_instructions_clear: "Cancella",
    ai_instructions_placeholder:
      'es. "La clip deve contenere momenti in cui succede X" oppure "Faccia di Tizio visibile per almeno 5 secondi"',
    ai_instructions_hint_html:
      'Le istruzioni su eventi/contenuti (EN o IT) funzionano in modalità <span class="mono">llm</span> / <span class="mono">hybrid</span> / <span class="mono">ollama</span> / <span class="mono">manual</span>; la durata del volto è verificata in locale sui fotogrammi video.',
    min_face_label: "Min. volto in camera (s)",

    face_refs_title: "Foto di Riferimento (Face ID)",
    face_refs_badge_auto: "Auto-match",
    face_refs_badge_selected: "{count} selezionat.",
    face_refs_name_placeholder: "Nome persona (es. Tizio)",
    face_refs_choose_photo: "Scegli foto",
    face_refs_add_btn: "Aggiungi Foto",
    face_refs_adding_btn: "Verifica volto...",
    face_refs_empty: "Nessuna foto di riferimento salvata.",
    face_refs_hint:
      'Cita il nome salvato nelle istruzioni AI (es. "la faccia di Tizio per 5s") oppure clicca una foto per filtrare le clip su quella persona.',
    face_refs_toggle_title: "Clicca per attivare/disattivare il filtro su {name}",
    face_refs_delete_title: "Elimina {name}",
    face_refs_err_name: "Inserisci prima il nome della persona.",
    face_refs_err_file: "Scegli prima un'immagine (JPG, PNG o WEBP).",
    face_refs_err_size: "La foto supera il limite di 10 MB.",
    face_refs_toast_added: "Foto di riferimento salvata per {name}",
    face_refs_toast_deleted: "Foto di riferimento {name} eliminata",
  },
};

export function resolveLocale(lang) {
  const clean = String(lang || (typeof document !== "undefined" ? document.documentElement.lang : "en") || "en")
    .trim()
    .toLowerCase();
  return clean.startsWith("it") ? "it" : "en";
}

export function t(key, lang = "en", vars = null) {
  const loc = resolveLocale(lang);
  const dict = TRANSLATIONS[loc] || TRANSLATIONS.en;
  let text = dict[key] ?? TRANSLATIONS.en[key] ?? key;
  if (vars && typeof vars === "object") {
    for (const [k, v] of Object.entries(vars)) {
      text = text.replaceAll(`{${k}}`, String(v));
    }
  }
  return text;
}
