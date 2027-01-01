FROM python:3

WORKDIR /usr/src/app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY poll.py outbox.py lockout.py ./

CMD [ "python", "-u", "poll.py" ]
