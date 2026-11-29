path = 'static/js/api.js'
content = open(path, 'rb').read()

old = (
    b'            if (typeof payload.code === "string" && typeof payload.message === "string") {\r\n'
    b'                throw new APIError(payload.message, response.status, payload.errors || {}, payload.code, payload.data);\r\n'
    b'            }\r\n'
    b'            const message = typeof payload.detail === "string"\r\n'
    b'                ? payload.detail\r\n'
    b'                : "We couldn\xe2\x80\x99t complete your request. Please try again.";\r\n'
    b'            throw new APIError(message, response.status, payload.errors || payload);\r\n'
)

new = (
    b'            const message = typeof payload.code === "string" && typeof payload.message === "string"\r\n'
    b'                ? payload.message\r\n'
    b'                : "We couldn\xe2\x80\x99t complete your request. Please try again.";\r\n'
    b'            throw new APIError(message, response.status, payload.errors || {}, payload.code || "", payload.data);\r\n'
)

assert old in content, f'Pattern not found'
result = content.replace(old, new, 1)
open(path, 'wb').write(result)
print('Patched OK')
