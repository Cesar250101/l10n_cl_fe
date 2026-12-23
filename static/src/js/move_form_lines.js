/** @odoo-module **/

// Toggles the full text of the "Etiqueta" cell in vendor bill / invoice lines
// when the expand icon (drawn by move_form.scss ::after) is clicked.
const SELECTOR = '[name="invoice_line_ids"] td.o_data_cell[name="name"]';
const ICON_WIDTH = 30;

document.addEventListener(
    "click",
    (ev) => {
        const cell = ev.target.closest && ev.target.closest(SELECTOR);
        if (!cell || cell.classList.contains("o_selected_cell")) {
            return;
        }
        if (!cell.closest(".o_form_sheet").querySelector(".o_cl_doc_header")) {
            return;
        }
        const rect = cell.getBoundingClientRect();
        if (ev.clientX < rect.right - ICON_WIDTH) {
            return;
        }
        // Do not let the list enter edit mode when only expanding the text.
        ev.stopPropagation();
        ev.preventDefault();
        cell.classList.toggle("o_cl_name_expanded");
    },
    true
);
