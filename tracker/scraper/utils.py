import traceback as tb

import requests

# Discord's embed limits. Exceeding the description limit makes the bot return 500, which used to
# surface as a task failure that replayed the whole batch and duplicated messages.
MAX_TITLE_LENGTH = 255
MAX_DESCRIPTION_LENGTH = 4096

# The bot adds every guild member to a new thread with its own retry loop, so a slow call is normal;
# a hung one must not hold a worker slot until the task time limit kills it mid-send.
POST_TIMEOUT_SECONDS = 15


def send_message(
    category: str,
    forum: str,
    thread: str,
    title: str,
    description: str,
    color: str = "",
    silent: bool = False,
) -> None:
    if len(title) > MAX_TITLE_LENGTH or "\n" in title:
        split_title = [t.strip() for t in title.split("\n")]
        if len(split_title[0]) > MAX_TITLE_LENGTH:
            description = title + "\n\n" + description
            title = title[: MAX_TITLE_LENGTH - 2] + "..."
        else:
            title = split_title[0]
            description = "\n".join(split_title[1:]) + "\n\n" + description

    if len(description) > MAX_DESCRIPTION_LENGTH:
        notice = "\n\n*[message tronqué]*"
        description = description[: MAX_DESCRIPTION_LENGTH - len(notice)] + notice

    data = {
        "category": category,
        "forum": forum,
        "thread": thread,
        "title": title,
        "description": description,
        "silent": silent,
    }

    if color:
        data["color"] = color

    r = requests.post(
        "http://discord:5000/post", json=data, timeout=POST_TIMEOUT_SECONDS
    )
    if r.status_code != 200:
        raise Exception(f"Failed to send message: {r.text}")


def send_error(
    category: str,
    thread: str,
    title: str,
) -> None:
    send_message(
        category=category,
        forum="errors",
        thread=thread,
        title=title,
        description=tb.format_exc(),
        color="ed1c25",
        silent=False,
    )
