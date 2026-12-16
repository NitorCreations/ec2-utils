import requests
import sys
import time
from datetime import datetime, timedelta
from dateutil import tz
from dateutil.relativedelta import relativedelta
from requests.adapters import HTTPAdapter
from retry import retry
from termcolor import colored
from urllib3.util.retry import Retry
from botocore.exceptions import ClientError, EndpointConnectionError
from threadlocal_aws.resources import cloudformation

IMDS_URL = "http://169.254.169.254/"


def get_retry(
    url,
    retries=5,
    backoff_factor=0.3,
    status_forcelist=(500, 502, 504),
    session=None,
    timeout=5,
):
    session = session or requests.Session()
    retry = Retry(
        total=retries,
        read=retries,
        connect=retries,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    headers = {}
    if url.startswith(IMDS_URL):
        token = _imds_token()
        if token:
            headers["X-aws-ec2-metadata-token"] = token
    return session.get(url, headers=headers, timeout=5)


def _imds_token():
    """Get an IMDSv2 session token, so that metadata reads work on instances
    that require IMDSv2 (HttpTokens: required). Returns None if the token
    endpoint is not available (e.g. in a container beyond the hop limit), in
    which case the IMDSv1 call is attempted. A few quick tries with a short
    timeout, so that an unreachable token endpoint does not delay the metadata
    read for long."""
    for _ in range(3):
        try:
            response = requests.put(
                IMDS_URL + "latest/api/token",
                headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"},
                timeout=1,
            )
            if response.status_code == 200:
                return response.text
        except requests.exceptions.RequestException:
            pass
        time.sleep(0.3)
    return None


def wait_net_service(server, port, timeout=None):
    """Wait for network service to appear
    @param timeout: in seconds, if None or 0 wait forever
    @return: True of False, if timeout is None may return only True or
             throw unhandled network exception
    """
    import socket
    import errno

    s = socket.socket()
    if sys.version < "3":
        # Just make this something that will not be throwns since python 2
        # just has socket.error
        ConnectionRefusedError = EndpointConnectionError
    if timeout:
        from time import time as now

        # time module is needed to calc timeout shared between two exceptions
        end = now() + timeout
    while True:
        try:
            if timeout:
                next_timeout = end - now()
                if next_timeout < 0:
                    return False
                else:
                    s.settimeout(next_timeout)
            s.connect((server, port))
        except socket.timeout as err:
            # this exception occurs only if timeout is set
            if timeout:
                return False
        except ConnectionRefusedError:
            s.close()
            return False
        except socket.error as err:
            # catch timeout exception from underlying network library
            # this one is different from socket.timeout
            if (
                not isinstance(err.args, tuple)
                or err[0] != errno.ETIMEDOUT
                or err[0] != errno.ECONNREFUSED
            ):
                raise
            elif err[0] == errno.ECONNREFUSED:
                s.close()
                return False
        else:
            s.close()
            return True


def prune_array(
    prunable,
    time_func,
    group_by_func,
    ten_minutely=None,
    hourly=None,
    daily=None,
    weekly=None,
    monthly=None,
    yearly=None,
    dry_run=False,
):
    keep = set()
    now = datetime.now(tz.UTC)

    if ten_minutely:
        _select_kept(
            keep,
            prunable,
            time_func,
            group_by_func,
            _start_of_ten_minutes,
            now - relativedelta(minutes=ten_minutely * 10),
            now,
        )
    if hourly:
        _select_kept(
            keep,
            prunable,
            time_func,
            group_by_func,
            _start_of_hour,
            now - relativedelta(hours=hourly),
            now,
        )
    if daily:
        _select_kept(
            keep,
            prunable,
            time_func,
            group_by_func,
            _start_of_day,
            now - relativedelta(days=daily),
            now,
        )
    if weekly:
        _select_kept(
            keep,
            prunable,
            time_func,
            group_by_func,
            _start_of_week,
            now - relativedelta(weeks=weekly),
            now,
        )
    if monthly:
        _select_kept(
            keep,
            prunable,
            time_func,
            group_by_func,
            _start_of_month,
            now - relativedelta(months=monthly),
            now,
        )
    if yearly:
        _select_kept(
            keep,
            prunable,
            time_func,
            group_by_func,
            _start_of_year,
            now - relativedelta(years=yearly),
            now,
        )

    delete = sorted(set(prunable) - keep, key=time_func, reverse=True)
    return keep, delete


def _start_of_ten_minutes(date):
    return date.replace(second=0, microsecond=0) - timedelta(minutes=date.minute % 10)


def _start_of_hour(date):
    return date.replace(minute=0, second=0, microsecond=0)


def _start_of_day(date):
    return date.replace(hour=0, minute=0, second=0, microsecond=0)


def _start_of_week(date):
    return date.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=date.weekday()
    )


def _start_of_month(date):
    return date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _start_of_year(date):
    return date.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)


def _select_kept(keep, objects, time_func, group_by_func, start_func, end, now):
    groups = {}
    for obj in objects:
        obj_time = time_func(obj)
        obj_group = group_by_func(obj)
        if obj_group not in groups:
            groups[obj_group] = {"curr": None, "prev": None}
        groups[obj_group]["curr"] = start_func(obj_time)
        if groups[obj_group]["curr"] != groups[obj_group]["prev"] and (
            obj_time > end or end > now
        ):
            keep.add(obj)
        groups[obj_group]["prev"] = groups[obj_group]["curr"]
        if obj_time and obj_time < end:
            return


def delete_selected(full_array, deleted, name_func, time_func, dry_run=False):
    has_deleted = False
    for obj in full_array:
        if obj not in deleted:
            print(
                colored("Skipping " + name_func(obj), "cyan")
                + " || "
                + time.strftime("%a, %d %b %Y %H:%M:%S", time_func(obj).timetuple())
            )
        else:
            print(
                colored("Deleting " + name_func(obj), "yellow")
                + " || "
                + time.strftime("%a, %d %b %Y %H:%M:%S", time_func(obj).timetuple())
            )
            has_deleted = True
            try:
                if not dry_run:
                    delete_object(obj)
                    time.sleep(0.3)
            except ClientError as err:
                print(
                    colored("Delete failed: " + err.response["Error"]["Message"], "red")
                )
    if not has_deleted:
        print(colored("Nothing to delete", "green"))


@retry(ClientError, tries=5, delay=1, backoff=3)
def delete_object(obj):
    obj.delete()


def best_effort_stacks():
    try:
        return stacks()
    except:
        return []


def stacks():
    return [stack.name for stack in cloudformation().stacks.all()]


def get_file_content(filename):
    with open(filename, "r") as f:
        return f.read()


def contains_key(dct, keyname):
    return keyname in dct and dct[keyname]
