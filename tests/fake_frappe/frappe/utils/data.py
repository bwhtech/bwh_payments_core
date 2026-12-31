import datetime
import math


def flt(s, precision=None, rounding_method=None):
	if s is None:
		return 0.0
	if isinstance(s, str):
		s = s.replace(",", "")
	try:
		num = float(s)
		if precision is not None:
			num = bankers_rounding_legacy(num, int(precision))
	except Exception:
		num = 0.0
	return num


def cint(s, default=0):
	if s is None:
		return default
	try:
		return int(s)
	except Exception:
		try:
			return int(float(s))
		except Exception:
			return default


def cstr(s, encoding="utf-8"):
	return "" if s is None else str(s)


# Frappe's default rounding method on a site with no System Settings choice.
def bankers_rounding_legacy(num, precision):
	multiplier = 10**precision
	num = round(num * multiplier if precision else num, 8)

	floor_num = math.floor(num)
	decimal_part = num - floor_num

	if not precision and decimal_part == 0.5:
		num = floor_num if (floor_num % 2 == 0) else floor_num + 1
	elif decimal_part == 0.5:
		num = floor_num + 1
	else:
		num = round(num)

	return (num / multiplier) if precision else num


def now_datetime():
	return datetime.datetime.now()


def get_datetime(value):
	return value if isinstance(value, datetime.datetime) else datetime.datetime.fromisoformat(str(value))


def time_diff_in_seconds(later, earlier):
	return (get_datetime(later) - get_datetime(earlier)).total_seconds()


def add_to_date(date, **interval):
	return get_datetime(date) + datetime.timedelta(**interval)
