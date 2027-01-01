frappe.ui.form.on("Jazira Kitchen Ticket", {
	refresh(frm) {
		if (frm.doc.stock_status === "Xato") {
			frm.add_custom_button(__("Ishlab chiqarishni qayta urinish"), () => {
				frappe.call({
					method: "jazira_app.kitchen.stock.retry_stock",
					args: { ticket: frm.doc.name },
					freeze: true,
					callback: (r) => {
						frappe.show_alert({ message: __("Holat: {0}", [r.message.status]), indicator: "blue" });
						frm.reload_doc();
					},
				});
			});
		}
		(frm.doc.stock_entries || "").split("\n").filter(Boolean).forEach((name) => {
			frm.add_custom_button(name, () => frappe.set_route("Form", "Stock Entry", name), __("Stock Entry"));
		});
	},
});
