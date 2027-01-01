import frappe

from ury.ury_pos.api import getRestaurantMenu as _ury_get_restaurant_menu


@frappe.whitelist()
def getRestaurantMenu(pos_profile, room=None, order_type=None):
	"""
	ury.ury_pos.api.getRestaurantMenu ustidan override.

	Nega kerak: ury faqat "URY Menu Item" qatoridagi `disabled` ni tekshiradi,
	Item kartochkasidagi `disabled` ni emas. Natijada ERPNext'da o'chirilgan
	tovarlar ham menyuga tushib, POS'da sotuvga chiqib qolardi.

	Bu yerda ury natijasi olinadi va Item darajasida o'chirilganlari
	ro'yxatdan chiqariladi. ury app'ning o'zi tegilmaydi — upstream
	yangilanishida konflikt bo'lmasin uchun.
	"""
	data = _ury_get_restaurant_menu(pos_profile, room=room, order_type=order_type)

	if not isinstance(data, dict):
		return data

	items = data.get("items") or []
	if not items:
		return data

	item_codes = [it.get("item") for it in items if it.get("item")]
	if not item_codes:
		return data

	disabled_items = set(
		frappe.get_all(
			"Item",
			filters={"name": ["in", item_codes], "disabled": 1},
			pluck="name",
		)
	)
	if not disabled_items:
		return data

	data["items"] = [it for it in items if it.get("item") not in disabled_items]

	frappe.logger("jazira_menu").debug(
		f"Menyudan o'chirilgan Item'lar chiqarildi: {len(disabled_items)} ta "
		f"({len(items)} → {len(data['items'])})"
	)

	return data
