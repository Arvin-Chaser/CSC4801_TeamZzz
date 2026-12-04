import re
from urllib.parse import unquote_to_bytes

from flask import Request, abort, request
from werkzeug.sansio.multipart import Data, Epilogue, Field, MultipartDecoder, NeedData


INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")
SINGLE_LINE_BREAK = re.compile(r"[\r\n]")
UTF8_SURROGATE = re.compile(rb"\xed[\xa0-\xbf][\x80-\xbf]")


class FormRequest(Request):
    def _get_stream_for_parsing(self):
        # Keep the bounded body available for fields whose decoder obscures invalid UTF-8.
        if self.mimetype in {"application/x-www-form-urlencoded", "multipart/form-data"}:
            self.get_data(cache=True)
        return super()._get_stream_for_parsing()


def _has_encoded_surrogate(name, value):
    if request.mimetype == "application/x-www-form-urlencoded" and ("\ufffd" in value or "%" in value):
        field_name = name.encode()
        for pair in request.get_data().split(b"&"):
            key, _, raw = pair.partition(b"=")
            if unquote_to_bytes(key.replace(b"+", b" ")) == field_name:
                if UTF8_SURROGATE.search(unquote_to_bytes(raw)):
                    return True
    if request.mimetype == "multipart/form-data" and "\ufffd" in value:
        raw = request.get_data()
        if UTF8_SURROGATE.search(raw):
            decoder = MultipartDecoder(request.mimetype_params["boundary"].encode("ascii"))
            decoder.receive_data(raw)
            decoder.receive_data(None)
            selected = False
            while not isinstance(event := decoder.next_event(), (Epilogue, NeedData)):
                if isinstance(event, Field):
                    selected = event.name == name
                elif isinstance(event, Data) and selected:
                    return UTF8_SURROGATE.search(event.data) is not None
    return False


def form_text(name: str) -> str:
    value = request.form.get(name, "")
    if INVALID_TEXT.search(value) or _has_encoded_surrogate(name, value):
        abort(400, description="Text fields must contain valid Unicode and no NUL characters")
    return value


def form_single_line_text(name: str, label: str = "Field") -> str:
    value = form_text(name)
    if SINGLE_LINE_BREAK.search(value):
        abort(400, description=f"{label} cannot contain line breaks")
    return value.strip()
