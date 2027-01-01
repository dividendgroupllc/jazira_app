frappe.ui.form.on("Kassa Bot", {
	refresh(frm) {
		frm.add_custom_button(__("Sinov xabari yuborish"), async () => {
			if (frm.is_dirty()) await frm.save();
			await frappe.call({
				method: "jazira_app.jazira_app.doctype.kassa_bot.kassa_bot.send_test",
				freeze: true,
				freeze_message: __("Yuborilmoqda..."),
			});
			frappe.show_alert({ message: __("Xabar guruhga yuborildi"), indicator: "green" });
		});
	},
});
